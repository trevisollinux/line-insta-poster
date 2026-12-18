"""Linha de comando: `python -m poster.cli <comando>`.

Comandos
  validate       valida a fila e mostra o que está elegível (não usa rede)
  publish        publica o próximo item da fila
  token          mostra quantos dias o token ainda tem
  refresh-token  renova o long-lived token e (opcional) grava no secret do repo
  curate         coleta o acervo, ranqueia e escreve queue/candidates.yaml
  story-metrics  captura as métricas dos stories no ar antes de expirarem
  reel-metrics   guarda views, alcance e visitas ao perfil dos Reels recentes
  watch-stories  avisa quando o dia passou sem o story esperado
  stories-cta    grava na imagem o CTA escrito em queue/stories.yaml
  stories-variante  foto nova e sem metadado para o story que já saiu
  dm-validar     valida dm/fluxos.yaml (respostas automáticas no direct)
  dm-simular     mostra o que o bot de DM responderia, sem rede
  dm-exportar    gera o JSON dos fluxos para o Cloudflare Worker

Códigos de saída: 0 sucesso, 1 falha (com alerta), 2 nada a fazer.
"""
from __future__ import annotations

import argparse
import dataclasses
import os
import random
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

from . import (
    REPO_ROOT,
    audiencia,
    conta as conta_mod,
    curadoria,
    espelho,
    falhas as falhas_mod,
    relatorio as relatorio_mod,
    drive,
    inbox as inbox_mod,
    metricas_reels,
    metricas_stories,
    proporcao,
    queue_file,
    rehost as rehost_mod,
    repeticao,
    state,
    vigia,
)
from .alerts import alert, write_summary
from .config import PublishConfig, env_str
from .graph import GRAPH_VERSION, GraphClient, GraphError
from .publisher import PublishError, publish_item
from .selection import select_next
from .token import refresh_long_lived_token, token_info, update_repo_secret

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_NOTHING = 2

# Trocável nos testes: a espera pela janela não pode dormir de verdade lá.
_dormir = time.sleep


def cmd_validate(args: argparse.Namespace) -> int:
    try:
        items = queue_file.load_queue(args.queue)
    except queue_file.QueueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_FAIL
    published = state.load_state(args.state)
    formatos = tuple(t for t in (args.media_type or "").upper().split(",") if t)
    selection = select_next(items, published, mode="order", media_types=formatos or None)
    print(f"fila válida: {len(items)} itens, {len(selection.eligible)} elegíveis")
    for item in selection.eligible:
        print(f"  elegível  {item.id} ({item.media_type}, peso {item.weight:g})")
    for pulado in selection.skipped:
        print(f"  pulado    {pulado.item_id}: {pulado.reason}")
    return EXIT_OK


def proporcao_de_story(item: queue_file.QueueItem) -> str:
    """Motivo para a foto de story não ir ao ar, ou vazio.

    Se a medição falhar (rede, arquivo), deixa passar: a URL quebrada a API
    recusa sozinha, e travar a publicação por falha de medição trocaria um
    risco pequeno por um dia sem story.
    """
    if item.media_type != "STORIES" or item.is_video:
        return ""
    try:
        largura, altura = proporcao.medir_url(item.url)
    except proporcao.ProporcaoError as exc:
        print(f"  aviso: não consegui medir a foto ({exc}) — segue sem a checagem")
        return ""
    return proporcao.problema(largura, altura)


def cmd_publish(args: argparse.Namespace) -> int:
    try:
        config = PublishConfig.from_env(dry_run=args.dry_run)
    except RuntimeError as exc:
        alert(str(exc))
        return EXIT_FAIL

    try:
        items = queue_file.load_queue(args.queue)
    except queue_file.QueueError as exc:
        alert(str(exc), webhook=config.alert_webhook)
        return EXIT_FAIL

    published = state.load_state(args.state)
    # A seleção enxerga este estado; o registro da publicação relê o arquivo.
    published_selecao = published

    # Item escolhido à mão: publica ele e só ele, mesmo já tendo saído e mesmo
    # dentro da janela de repetição. É disparo humano, de propósito — a fila
    # automática continua com as regras dela.
    if args.item:
        items = [i for i in items if i.id == args.item]
        if not items:
            alert(f"item '{args.item}' não está na fila {args.queue}", webhook=config.alert_webhook)
            return EXIT_FAIL
        published_selecao = [e for e in published if e.item_id != args.item]
        args.repetir_apos_dias = 0

    seed = env_str("IG_SELECTION_SEED")
    formatos = tuple(t for t in (args.media_type or "").upper().split(",") if t)

    # Faixa de horário: story só vai ao ar dentro dela. O cron do GitHub atrasa
    # de 3h20 a 5h24 e já passou disso; sem esta trava, um disparo atrasado
    # publicaria de madrugada. Cedo demais (até --espera-max-min antes), espera
    # a janela abrir — perder o story por minutos seria pior. Depois do fim,
    # desiste: o dia seguinte tem os horários dele.
    if args.janela:
        try:
            inicio, fim = vigia.ler_janela(args.janela)
        except ValueError as exc:
            alert(str(exc), webhook=config.alert_webhook)
            return EXIT_FAIL
        local = datetime.now(timezone(timedelta(hours=vigia.BRT_OFFSET)))
        espera = vigia.minutos_ate_a_janela(local, inicio, fim)
        faixa = f"{inicio:02d}h-{fim:02d}h"
        if espera is None or espera > args.espera_max_min:
            motivo = "já passou do fim" if espera is None else f"abre só em {espera} min"
            print(f"são {local:%H:%M} e a janela {faixa} {motivo} — não publico agora")
            write_summary(
                "### Instagram — fora da janela\n\n"
                f"Disparo às {local:%H:%M}; story só sai entre {faixa}."
            )
            return EXIT_NOTHING
        if espera:
            print(f"são {local:%H:%M}; espero {espera} min a janela {faixa} abrir")
            if not config.dry_run:
                _dormir(espera * 60)

    # A execução de recuperação existe para o dia que perdeu um horário — não
    # para acrescentar publicação em dia normal. Sem este limite, ela viraria
    # um story a mais calado, em cima do horário pior de todos.
    if args.max_por_dia > 0:
        agora = datetime.now(timezone.utc)
        ja_saiu = vigia.publicados_hoje(
            published, agora, media_type=formatos[0] if len(formatos) == 1 else ""
        )
        if ja_saiu >= args.max_por_dia:
            print(
                f"o dia já tem {ja_saiu} publicação(ões) e o limite é "
                f"{args.max_por_dia} — nada a recuperar"
            )
            write_summary(
                "### Instagram — nada a recuperar\n\n"
                f"O dia já tem {ja_saiu} publicação(ões), que é o esperado."
            )
            return EXIT_NOTHING
        print(f"recuperação: o dia tem {ja_saiu} de {args.max_por_dia} — publicando")
    registros = falhas_mod.carregar(args.falhas)
    travados = dict(falhas_mod.bloqueados(registros))
    escopo = f" ({args.media_type.upper()})" if args.media_type else ""

    client = None
    tentados: list[str] = []
    ultimo_erro = ""
    # Inicializados antes do laço de propósito: o `break` de "acabaram os
    # elegíveis" pula o else do for, e sem isto a variável chega no fim sem
    # valor. Foi assim que o teste pegou o defeito.
    item = None
    outcome = None
    selection = None
    metricas = None
    repetindo = False

    # Tenta mais de um item na mesma execução. Uma mídia recusada pela Meta
    # deixaria o dia sem story se a execução desistisse nela — e foi o que
    # aconteceu em 23/09, com três fotos seguidas no mesmo formato ruim.
    for _ in range(max(1, args.tentativas)):
        selection = select_next(
            items,
            published_selecao,
            mode=config.selection_mode,
            rng=random.Random(seed) if seed else None,
            media_types=formatos or None,
            bloqueados=travados,
            incluir_manuais=bool(args.item),
        )

        if not tentados:
            print(f"fila{escopo}: {len(items)} itens, {len(selection.eligible)} elegíveis")
            for pulado in selection.skipped:
                print(f"  pulado {pulado.item_id}: {pulado.reason}")

        # Foto nova sempre ganha: a repetição só entra quando a seleção normal
        # não achou nada. Ver poster/repeticao.py.
        if selection.item is None and args.repetir_apos_dias > 0:
            if metricas is None:
                metricas = metricas_stories.carregar(args.metricas)
            selection = repeticao.selecionar(
                items,
                published,
                metricas,
                apos_dias=args.repetir_apos_dias,
                media_types=formatos or None,
                bloqueados=travados,
            )
            if not repetindo:
                repetindo = True
                print(
                    f"nada novo na fila — repetição liberada após "
                    f"{args.repetir_apos_dias} dias: {len(selection.eligible)} candidato(s)"
                )

        if selection.item is None:
            break

        item = selection.item
        marca = " — repetição" if repetindo else ""
        print(f"escolhido: {item.id} ({item.media_type}){marca}")

        if config.dry_run:
            write_summary(
                f"### Instagram — dry run\n\nEscolhido: `{item.id}` ({item.media_type}){marca}\n"
            )
            print("dry run — nada foi enviado à Graph API")
            return EXIT_OK

        # jsDelivr às vezes devolve 404 para arquivo que existe, e a Meta
        # recusa a página de erro como "não é foto nem vídeo" (14/10).
        if len(item.urls) == 1:
            url = espelho.url_que_funciona(item.url, is_video=item.is_video)
            if url != item.url:
                item = dataclasses.replace(item, urls=(url,))

        # A API aceita foto de story em qualquer proporção e estica em silêncio
        # a que não é 9:16. A importação já barra; isto pega o que entrou na
        # fila antes da trava ou foi posto à mão.
        torta = proporcao_de_story(item)
        if torta:
            ultimo_erro = torta
            tentados.append(item.id)
            registros = falhas_mod.quarentenar(registros, item.id, torta)
            falhas_mod.gravar(registros, args.falhas)
            travados[item.id] = torta
            print(f"  pulado, não vai ao ar: {torta}")
            alert(
                f"story '{item.id}' tirado da fila: {torta}",
                webhook=config.alert_webhook,
                context={"item_id": item.id, "url": item.url},
            )
            continue

        if client is None:
            client = GraphClient(config.access_token, version=config.graph_version)
            log_token_validity(config)

        try:
            outcome = publish_item(
                client,
                config.ig_user_id,
                item,
                poll_interval=config.poll_interval,
                poll_timeout=config.poll_timeout,
                min_quota_left=config.min_quota_left,
            )
        except PublishError as exc:
            ultimo_erro = str(exc)
            tentados.append(item.id)
            registros = falhas_mod.registrar(registros, item.id, ultimo_erro)
            falhas_mod.gravar(registros, args.falhas)
            travados[item.id] = "falhou nesta execução"
            quantas = registros[item.id]["tentativas"]
            print(f"  falhou ({quantas}x): {ultimo_erro}")
            if falhas_mod.em_quarentena(registros[item.id]):
                alert(
                    f"item '{item.id}' entrou em quarentena depois de {quantas} "
                    f"falhas e não será mais escolhido: {ultimo_erro}",
                    webhook=config.alert_webhook,
                    context={"item_id": item.id},
                )
            continue

        # Publicou: o histórico de falhas dele não interessa mais.
        registros = falhas_mod.limpar(registros, item.id)
        falhas_mod.gravar(registros, args.falhas)
        break

    if not tentados and (selection is None or selection.item is None):
        write_summary(
            "### Instagram — nada a publicar\n\n"
            f"{len(items)} itens na fila, nenhum elegível. Abasteça `queue/posts.yaml`."
        )
        print("nenhum item elegível — nada publicado")
        return EXIT_NOTHING

    if outcome is None:
        alert(
            f"{len(tentados)} item(ns) tentado(s) e nenhum publicado. Último erro: "
            f"{ultimo_erro or 'sem erro registrado'}",
            webhook=config.alert_webhook,
            context={"tentados": tentados},
        )
        write_summary(
            "### Instagram — nada publicado\n\n"
            f"Tentei {len(tentados)}: {', '.join(f'`{i}`' for i in tentados)}.\n\n"
            f"Último erro: {ultimo_erro}\n"
        )
        return EXIT_FAIL

    state.append_entry(outcome.to_entry(), args.state)
    quota = (
        f"{outcome.quota_usage}/{outcome.quota_total}"
        if outcome.quota_usage is not None
        else "desconhecido"
    )
    print(f"publicado: {outcome.media_id} ({outcome.permalink or 'sem permalink'})")
    write_summary(
        "### Instagram — publicado\n\n"
        f"- item: `{item.id}` ({item.media_type}){' — repetição' if repetindo else ''}\n"
        f"- media id: `{outcome.media_id}`\n"
        f"- permalink: {outcome.permalink or '—'}\n"
        f"- limite 24h: {quota}\n"
    )
    return EXIT_OK


def cmd_token(args: argparse.Namespace) -> int:
    access_token = env_str("IG_ACCESS_TOKEN")
    app_id, app_secret = env_str("META_APP_ID"), env_str("META_APP_SECRET")
    faltando = [
        nome
        for nome, valor in (
            ("IG_ACCESS_TOKEN", access_token),
            ("META_APP_ID", app_id),
            ("META_APP_SECRET", app_secret),
        )
        if not valor
    ]
    if faltando:
        print(f"variáveis ausentes: {', '.join(faltando)}", file=sys.stderr)
        return EXIT_FAIL
    try:
        info = token_info(access_token, app_id, app_secret)
    except GraphError as exc:
        alert(f"validade do token não verificada: {exc}", webhook=env_str("IG_ALERT_WEBHOOK"))
        return EXIT_FAIL
    print(info.describe())
    print(f"escopos: {', '.join(info.scopes) or '—'}")
    write_summary(f"### Token do Instagram\n\n{info.describe()}\n")
    dias = info.days_left()
    if not info.is_valid or (dias is not None and dias <= args.warn_days):
        alert(f"token do Instagram: {info.describe()}", webhook=env_str("IG_ALERT_WEBHOOK"))
        return EXIT_FAIL
    return EXIT_OK


def cmd_refresh_token(args: argparse.Namespace) -> int:
    webhook = env_str("IG_ALERT_WEBHOOK")
    access_token = env_str("IG_ACCESS_TOKEN")
    app_id, app_secret = env_str("META_APP_ID"), env_str("META_APP_SECRET")
    if not (access_token and app_id and app_secret):
        alert(
            "renovação de token exige IG_ACCESS_TOKEN, META_APP_ID e META_APP_SECRET",
            webhook=webhook,
        )
        return EXIT_FAIL

    try:
        novo, expira = refresh_long_lived_token(access_token, app_id, app_secret)
    except GraphError as exc:
        alert(f"renovação do token falhou: {exc}", webhook=webhook)
        return EXIT_FAIL

    validade = expira.date().isoformat() if expira else "sem data informada"
    print(f"token renovado — válido até {validade}")

    if args.secret_repo:
        try:
            update_repo_secret(
                args.secret_repo, args.secret_name, novo, env_str("GH_SECRETS_TOKEN")
            )
        except (RuntimeError, OSError) as exc:
            alert(
                f"token renovado mas o secret {args.secret_name} NÃO foi atualizado: {exc}",
                webhook=webhook,
            )
            return EXIT_FAIL
        print(f"secret {args.secret_name} atualizado em {args.secret_repo}")

    write_summary(f"### Token renovado\n\nVálido até **{validade}**.\n")
    return EXIT_OK


def cmd_audience(args: argparse.Namespace) -> int:
    """Mostra em que horas os seguidores estão online."""
    access_token, ig_user_id = env_str("IG_ACCESS_TOKEN"), env_str("IG_USER_ID")
    if not (access_token and ig_user_id):
        print("IG_ACCESS_TOKEN e IG_USER_ID são obrigatórios", file=sys.stderr)
        return EXIT_FAIL

    client = GraphClient(access_token, version=env_str("IG_GRAPH_VERSION", GRAPH_VERSION))
    try:
        serie = audiencia.online_followers(client, ig_user_id)
    except GraphError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_FAIL

    por_hora = audiencia.por_hora_local(serie, offset=args.utc_offset)
    if not por_hora:
        # A API responde 200 com a série vazia quando não há dado suficiente —
        # conta pequena, ou a métrica descontinuada devolvendo casca vazia.
        print(
            "a API respondeu sem dados de seguidores online. Acontece com conta "
            "abaixo do mínimo de seguidores que a Meta exige para essa métrica, e "
            "com contas onde ela já foi descontinuada. O histórico dos próprios "
            "posts continua sendo a fonte utilizável."
        )
        write_summary(
            "### Seguidores online por hora\n\n"
            "A API respondeu sem dados. Use o histórico dos posts.\n"
        )
        return EXIT_NOTHING

    pico = max(por_hora.values()) or 1
    linhas = ["| hora | seguidores online (mediana) |", "|---|---|"]
    print(f"{len(serie)} dias de dados | fuso UTC{args.utc_offset:+d}\n")
    for hora, valor in por_hora.items():
        barra = "█" * int(valor / pico * 30)
        print(f"{hora:02d}h | {valor:8.0f} {barra}")
        linhas.append(f"| {hora:02d}h | {valor:.0f} |")

    melhores = audiencia.melhores_horas(por_hora)
    resumo = ", ".join(f"{h:02d}h ({v:.0f})" for h, v in melhores)
    print(f"\nmaior audiência: {resumo}")
    write_summary(
        "### Seguidores online por hora\n\n"
        + "\n".join(linhas)
        + f"\n\n**Maior audiência:** {resumo}\n\n"
        "Isto mede presença, não interesse: diz onde há gente, não o que rende.\n"
    )
    return EXIT_OK


def cmd_story_metrics(args: argparse.Namespace) -> int:
    """Captura as insights dos stories que estão no ar e guarda em CSV.

    Story vive 24h e a API não devolve o que já expirou, então o que não for
    capturado enquanto está no ar está perdido para sempre. Por isso o comando
    é tolerante: story sem insight não derruba a captura dos outros.
    """
    access_token, ig_user_id = env_str("IG_ACCESS_TOKEN"), env_str("IG_USER_ID")
    if not (access_token and ig_user_id):
        print("IG_ACCESS_TOKEN e IG_USER_ID são obrigatórios", file=sys.stderr)
        return EXIT_FAIL

    client = GraphClient(access_token, version=env_str("IG_GRAPH_VERSION", GRAPH_VERSION))
    try:
        ativos = metricas_stories.stories_ativos(client, ig_user_id)
    except GraphError as exc:
        alert(f"não consegui listar os stories no ar: {exc}")
        return EXIT_FAIL

    novas: list[dict[str, str]] = []
    pontos: list[dict[str, str]] = []
    falhas: list[str] = []
    for story in ativos:
        media_id = str(story.get("id") or "")
        try:
            medidas = metricas_stories.insights(client, media_id)
        except GraphError as exc:
            falhas.append(f"{media_id}: {exc}")
            medidas = {}
        novas.append(metricas_stories.montar_linha(story, medidas, offset=args.utc_offset))
        pontos.append(metricas_stories.montar_ponto(story, medidas, offset=args.utc_offset))

    existentes = metricas_stories.carregar(args.csv)
    linhas = metricas_stories.gravar(
        metricas_stories.mesclar(existentes, novas), args.csv
    )

    # A curva guarda cada leitura; o histórico guarda só o total de cada story.
    curva = metricas_stories.anexar_curva(
        metricas_stories.carregar_curva(args.curva), pontos
    )
    metricas_stories.gravar_curva(
        metricas_stories.aplicar_posicao(curva, linhas), args.curva
    )

    print(
        f"{len(ativos)} stories no ar | {len(linhas)} no histórico | "
        f"{len(curva)} pontos de curva"
    )
    for falha in falhas:
        print(f"  sem insights  {falha}", file=sys.stderr)

    cabecalho = f"### Stories capturados\n\n{len(ativos)} no ar, {len(linhas)} no histórico.\n"
    write_summary(cabecalho + "\n" + metricas_stories.resumo(linhas, metrica=args.metric))
    if args.report:
        os.makedirs(os.path.dirname(args.report) or ".", exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as handle:
            handle.write(metricas_stories.resumo(linhas, metrica=args.metric))

    if not ativos:
        # Nada no ar não é erro: é o estado normal da conta fora da janela de 24h.
        return EXIT_NOTHING
    return EXIT_OK


def cmd_reel_metrics(args: argparse.Namespace) -> int:
    """Mede os Reels da janela recente e guarda total e curva em CSV.

    Reel não expira, então perder uma execução só abre um buraco na curva — a
    próxima captura recupera o total. Por isso Reel sem insight não derruba os
    outros: fica com curtida e comentário da listagem e segue.
    """
    access_token, ig_user_id = env_str("IG_ACCESS_TOKEN"), env_str("IG_USER_ID")
    if not (access_token and ig_user_id):
        print("IG_ACCESS_TOKEN e IG_USER_ID são obrigatórios", file=sys.stderr)
        return EXIT_FAIL

    client = GraphClient(access_token, version=env_str("IG_GRAPH_VERSION", GRAPH_VERSION))
    try:
        reels = metricas_reels.listar_reels(client, ig_user_id, janela_dias=args.janela_dias)
    except GraphError as exc:
        alert(f"não consegui listar os Reels: {exc}")
        return EXIT_FAIL

    robo = metricas_reels.origens(state.load_state(args.state))
    agora = datetime.now(timezone.utc)
    novas: list[dict[str, str]] = []
    falhas: list[str] = []
    for reel in reels:
        try:
            medidas = metricas_reels.insights(client, reel.id)
        except GraphError as exc:
            falhas.append(f"{reel.id}: {exc}")
            medidas = {}
        novas.append(
            metricas_reels.montar_linha(
                reel, medidas, robo=robo, offset=args.utc_offset, agora=agora
            )
        )

    linhas = metricas_reels.gravar(
        metricas_reels.mesclar(metricas_reels.carregar(args.csv), novas), args.csv
    )
    curva = metricas_reels.gravar_curva(
        metricas_reels.anexar_curva(
            metricas_reels.carregar_curva(args.curva),
            [metricas_reels.montar_ponto(linha) for linha in novas],
        ),
        args.curva,
    )

    print(f"{len(reels)} Reels na janela | {len(linhas)} no histórico | {len(curva)} pontos de curva")
    for falha in falhas:
        print(f"  sem insights  {falha}", file=sys.stderr)

    texto = metricas_reels.resumo(linhas, curva)
    write_summary(texto)
    if args.report:
        os.makedirs(os.path.dirname(args.report) or ".", exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as handle:
            handle.write(texto)

    if not reels:
        return EXIT_NOTHING
    return EXIT_OK


def cmd_watch_stories(args: argparse.Namespace) -> int:
    """Compara os stories que o dia deveria ter com os que saíram.

    Não falha o job quando encontra um buraco: quem avisa é a issue. Job
    vermelho aqui confundiria "o vigia quebrou" com "a publicação faltou", que
    são problemas diferentes e com donos diferentes.
    """
    publicados = state.load_state(args.state)
    diagnostico = vigia.avaliar(
        publicados,
        caminho_workflow=args.workflow,
        offset=args.utc_offset,
        tolerancia_min=args.tolerancia,
    )

    print(
        f"{diagnostico.agora:%d/%m %H:%M} | esperados {diagnostico.esperados} | "
        f"publicados {diagnostico.publicados}"
    )
    if args.simular:
        # Ensaio: exercita o caminho inteiro, inclusive a criação da issue.
        print("ensaio do alarme — forçando um buraco")
        diagnostico = vigia.simulado(diagnostico)
    if diagnostico.ok:
        print("nada faltando")
        return EXIT_NOTHING

    corpo = vigia.relatorio_markdown(diagnostico)
    print(corpo)
    write_summary(f"### ⚠️ {vigia.titulo(diagnostico)}\n\n{corpo}")
    if args.report:
        os.makedirs(os.path.dirname(args.report) or ".", exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as handle:
            handle.write(corpo)
    if args.title_file:
        with open(args.title_file, "w", encoding="utf-8") as handle:
            handle.write(vigia.titulo(diagnostico))
    return EXIT_OK


def cmd_account_metrics(args: argparse.Namespace) -> int:
    """Guarda um dia por linha das métricas da conta.

    Pede uma janela de dias e regrava todas as datas que vierem: a captura que
    o agendador perdeu ontem se conserta hoje sozinha. É o contrário do
    coletor de story, onde o que não foi lido a tempo está perdido.
    """
    access_token, ig_user_id = env_str("IG_ACCESS_TOKEN"), env_str("IG_USER_ID")
    if not (access_token and ig_user_id):
        print("IG_ACCESS_TOKEN e IG_USER_ID são obrigatórios", file=sys.stderr)
        return EXIT_FAIL

    client = GraphClient(access_token, version=env_str("IG_GRAPH_VERSION", GRAPH_VERSION))

    try:
        series = conta_mod.insights(client, ig_user_id, dias=args.dias)
    except GraphError as exc:
        alert(f"não consegui ler as métricas da conta: {exc}")
        return EXIT_FAIL

    # O retrato é secundário: se ele falhar, a série ainda vale. Derrubar a
    # captura inteira por causa do contador de seguidores seria perder o dado
    # que não volta por causa do dado que volta.
    retrato: dict[str, int] = {}
    try:
        retrato = conta_mod.perfil(client, ig_user_id)
    except GraphError as exc:
        print(f"aviso: não li seguidores/publicações ({exc})")

    if not series:
        print("a API não devolveu métrica de conta nesta janela")
        return EXIT_NOTHING

    novas = conta_mod.montar_linhas(series, retrato)
    linhas = conta_mod.gravar(
        conta_mod.mesclar(conta_mod.carregar(args.arquivo), novas), args.arquivo
    )

    ultima = linhas[-1]
    print(f"{len(novas)} dia(s) atualizados em {args.arquivo}")
    resumo = " · ".join(
        f"{campo}: {ultima.get(campo) or '—'}"
        for campo in ("seguidores", "reach", "profile_views", "website_clicks")
    )
    print(f"último dia ({ultima.get('data')}): {resumo}")
    write_summary(
        f"### Métricas da conta\n\n- dias atualizados: {len(novas)}\n"
        f"- último dia ({ultima.get('data')}): {resumo}\n"
    )
    return EXIT_OK


def cmd_weekly_report(args: argparse.Namespace) -> int:
    """Resume a semana — o contrário do vigia.

    O vigia avisa quando algo quebrou. Este conta o que aconteceu quando nada
    quebrou, que é a informação que some: os números ficam no CSV, e CSV
    ninguém abre de segunda de manhã.
    """
    fuso = timezone(timedelta(hours=relatorio_mod.BRT_OFFSET))
    agora = datetime.now(timezone.utc).astimezone(fuso)

    publicados = state.load_state(args.state)
    da_semana = relatorio_mod.semana(publicados, agora=agora, dias=args.dias)
    metricas = metricas_stories.carregar(args.metricas)
    juntados = relatorio_mod.juntar(da_semana, metricas)

    try:
        itens = queue_file.load_queue(args.queue)
        restantes = vigia.avaliar_fila(itens, publicados).restantes
    except queue_file.QueueError:
        restantes = 0

    hoje, antes = relatorio_mod.conta_na_semana(
        conta_mod.carregar(args.conta), agora=agora, dias=args.dias
    )

    resumo = relatorio_mod.Resumo(
        inicio=agora - timedelta(days=args.dias),
        fim=agora,
        publicados=juntados,
        fila_restante=restantes,
        conta_hoje=hoje,
        conta_antes=antes,
    )

    corpo = relatorio_mod.markdown(resumo)
    print(corpo)
    write_summary(f"### {relatorio_mod.titulo(agora)}\n\n{corpo}")
    if args.report:
        os.makedirs(os.path.dirname(args.report) or ".", exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as handle:
            handle.write(corpo)
    if args.title_file:
        with open(args.title_file, "w", encoding="utf-8") as handle:
            handle.write(relatorio_mod.titulo(agora))
    return EXIT_OK


def cmd_watch_queue(args: argparse.Namespace) -> int:
    """Avisa enquanto ainda dá tempo de abastecer a fila."""
    try:
        itens = queue_file.load_queue(args.queue)
    except queue_file.QueueError as exc:
        alert(str(exc))
        return EXIT_FAIL

    publicados = state.load_state(args.state)
    estoque = vigia.avaliar_fila(itens, publicados, minimo=args.minimo)
    agora = datetime.now(timezone(timedelta(hours=vigia.BRT_OFFSET)))

    print(f"fila de stories: {estoque.restantes} elegíveis (mínimo {estoque.minimo})")
    if args.simular:
        print("ensaio do alarme — forçando fila curta")
        estoque = vigia.Estoque(restantes=0, minimo=args.minimo, dias=0.0)
    if estoque.ok:
        return EXIT_NOTHING

    corpo = vigia.relatorio_fila_markdown(estoque)
    titulo = vigia.titulo_fila(estoque, agora)
    print(corpo)
    write_summary(f"### ⚠️ {titulo}\n\n{corpo}")
    if args.report:
        os.makedirs(os.path.dirname(args.report) or ".", exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as handle:
            handle.write(corpo)
    if args.title_file:
        with open(args.title_file, "w", encoding="utf-8") as handle:
            handle.write(("[teste] " if args.simular else "") + titulo)
    return EXIT_OK


def cmd_stories_cta(args: argparse.Namespace) -> int:
    """Gera as imagens com CTA e aponta a fila de stories para elas."""
    from . import cta as cta_mod

    def ler_origem(url: str) -> bytes:
        if args.origem_local:
            local = os.path.join(args.origem_local, url.rsplit("/", 1)[-1])
            if os.path.exists(local):
                with open(local, "rb") as handle:
                    return handle.read()
        pedido = urllib.request.Request(url, headers={"User-Agent": "line-insta-poster"})
        with urllib.request.urlopen(pedido, timeout=60) as resposta:
            return resposta.read()

    itens = inbox_mod.load_drafts(args.queue)
    resultado = cta_mod.aplicar(
        itens,
        ler_origem=ler_origem,
        raiz=args.raiz,
        repo=args.repo or env_str("GITHUB_REPOSITORY") or "trevisollinux/line-insta-poster",
        branch=args.branch,
        forcar=args.forcar,
    )
    if resultado.gerados or resultado.removidos:
        inbox_mod.write_drafts(itens, args.queue)

    linhas = [
        f"CTA gerado: {len(resultado.gerados)} · já em dia: {len(resultado.mantidos)} "
        f"· CTA retirado: {len(resultado.removidos)} · falhas: {len(resultado.falhas)}"
    ]
    linhas += [f"- gerado: {i}" for i in resultado.gerados]
    linhas += [f"- retirado: {i}" for i in resultado.removidos]
    linhas += [f"- FALHOU {f}" for f in resultado.falhas]
    print("\n".join(linhas))
    write_summary("\n".join(linhas) + "\n")

    # Valida a fila depois de mexer: arquivo que sai daqui inválido pararia a
    # publicação inteira, não só o item.
    queue_file.load_queue(args.queue)
    return EXIT_FAIL if resultado.falhas else EXIT_OK


def cmd_stories_variante(args: argparse.Namespace) -> int:
    """Gera foto nova (editada e sem metadado) para cada story que já saiu."""
    from . import variante as variante_mod

    repo = args.repo or env_str("GITHUB_REPOSITORY") or "trevisollinux/line-insta-poster"

    def ler_origem(url: str) -> bytes:
        # Arquivo deste repositório lê do disco: o jsDelivr pode ainda não ter
        # o arquivo que acabou de ser commitado.
        marca = f"/{repo}@"
        if marca in url:
            local = os.path.join(args.raiz, url.split(marca, 1)[1].split("/", 1)[1])
            if os.path.exists(local):
                with open(local, "rb") as handle:
                    return handle.read()
        pedido = urllib.request.Request(url, headers={"User-Agent": "line-insta-poster"})
        with urllib.request.urlopen(pedido, timeout=60) as resposta:
            return resposta.read()

    itens = inbox_mod.load_drafts(args.queue)
    resultado = variante_mod.aplicar(
        itens,
        state.load_state(args.state),
        ler_origem=ler_origem,
        raiz=args.raiz,
        repo=repo,
        branch=args.branch,
        agora=datetime.now(timezone.utc),
    )
    if resultado.geradas:
        inbox_mod.write_drafts(itens, args.queue)

    linhas = [f"variantes novas: {len(resultado.geradas)} · falhas: {len(resultado.falhas)}"]
    linhas += [f"- nova: {i}" for i in resultado.geradas]
    linhas += [f"- FALHOU {f}" for f in resultado.falhas]
    print("\n".join(linhas))
    write_summary("\n".join(linhas) + "\n")

    queue_file.load_queue(args.queue)
    if resultado.falhas:
        return EXIT_FAIL
    return EXIT_OK if resultado.geradas else EXIT_NOTHING


def cmd_inbox(args: argparse.Namespace) -> int:
    """Importa o que a curadoria humana largou na pasta do Drive."""
    webhook = env_str("IG_ALERT_WEBHOOK")
    credencial = env_str("GDRIVE_SERVICE_ACCOUNT")
    pasta = args.folder_id or env_str("GDRIVE_FOLDER_ID")
    if not (credencial and pasta):
        print(
            "GDRIVE_SERVICE_ACCOUNT e GDRIVE_FOLDER_ID são obrigatórios",
            file=sys.stderr,
        )
        return EXIT_FAIL

    try:
        token = drive.access_token(credencial)
        # Confirma o acesso antes de listar: pasta não compartilhada devolve
        # lista vazia, indistinguível de pasta sem fotos.
        nome_pasta = drive.folder_name(token, pasta)
        print(f"pasta: '{nome_pasta}'")
        # Raiz mais um nível de subpastas: o nome da subpasta vira o tipo de
        # conteúdo do item. Quem larga na raiz continua sendo importado.
        arquivos = drive.list_tree(token, pasta)
    except drive.DriveError as exc:
        alert(str(exc), webhook=webhook)
        return EXIT_FAIL

    # Pasta segurada (queue/pastas_ignoradas.yaml) sai antes de tudo, e sem
    # registro: o conteúdo dela entra sozinho quando a pasta for liberada.
    arquivos, segurados = inbox_mod.separar_ignorados(
        arquivos, inbox_mod.load_ignoradas(args.ignoradas)
    )
    if segurados:
        pastas = sorted({a.pasta for a in segurados})
        print(
            f"pasta: {len(segurados)} arquivo(s) segurado(s) em "
            f"{', '.join(pastas)} (queue/pastas_ignoradas.yaml)"
        )

    # Legenda não é mídia: sai da lista antes da triagem, senão todo .txt
    # apareceria como "recusado pelo formato" e o aviso perderia o sentido.
    midias, legendas, orfas = inbox_mod.separar_legendas(arquivos)
    for orfa in orfas:
        print(f"  legenda sem mídia correspondente: {orfa.name}")

    ja_importados = inbox_mod.load_imported(args.state_file)
    novos, repetidos, recusados = inbox_mod.triagem(midias, ja_importados)
    print(
        f"pasta: {len(midias)} mídias e {len(legendas) + len(orfas)} legendas — "
        f"{len(novos)} novas, {len(repetidos)} já importadas, "
        f"{len(recusados)} recusadas pelo formato"
    )
    for arquivo in recusados:
        print(f"  recusado {arquivo.name}: {arquivo.motivo_recusa}")

    importados: list[tuple[drive.DriveFile, str]] = []
    falhas: list[tuple[str, str]] = []
    tortas: list[tuple[drive.DriveFile, str]] = []
    rascunhos: list[dict] = []
    posts: list[dict] = []
    destino_midia = os.path.join(args.media_dir, inbox_mod.MEDIA_SUBDIR)

    for arquivo in novos:
        nome = inbox_mod.media_filename(arquivo)
        destino = os.path.join(destino_midia, nome)
        para_feed = inbox_mod.slugify(arquivo.pasta) == inbox_mod.PASTA_FEED
        try:
            drive.download(token, arquivo, destino)
            if arquivo.precisa_converter:
                drive.converter_para_jpeg(destino)
                print(f"  convertido para JPEG: {arquivo.name}")
            # Feed aceita 4:5 e quadrado; só o story estica o que não é 9:16.
            motivo = "" if para_feed else inbox_mod.problema_de_story(arquivo, destino)
        except (drive.DriveError, proporcao.ProporcaoError) as exc:
            falhas.append((arquivo.name, str(exc)))
            continue
        if motivo:
            # Fica fora da fila e do repositório de mídia, mas entra no
            # registro: assim é avisada uma vez, e não a cada importação.
            # A versão reenquadrada é outro arquivo no Drive e entra sozinha.
            os.remove(destino)
            tortas.append((arquivo, motivo))
            ja_importados[arquivo.id] = inbox_mod.Imported(
                drive_id=arquivo.id,
                name=arquivo.name,
                path="",
                url="",
                imported_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                recusado=motivo,
            )
            print(f"  recusado {arquivo.name}: {motivo}")
            continue
        url = inbox_mod.media_public_url(args.media_repo, args.branch, nome)
        importados.append((arquivo, url))

        if para_feed:
            texto = ""
            legenda = legendas.get(arquivo.base)
            if legenda is not None:
                try:
                    texto = drive.baixar_texto(token, legenda)
                except drive.DriveError as exc:
                    # Sem legenda o post entra em branco e sem aprovação — o
                    # que é recuperável. Perder a mídia não seria.
                    print(f"  aviso: {exc}")
            item = inbox_mod.draft_feed(arquivo, url, texto)
            posts.append(item)
            if item["reviewed_price"]:
                estado = "preço conferido"
            elif inbox_mod.menciona_preco(item["caption"]):
                estado = "PARADO (legenda fala de preço e falta 'preço conferido')"
            else:
                estado = "sem preço na legenda — nada a conferir"
            print(f"  feed: {arquivo.name} → {estado}")
        else:
            rascunhos.append(inbox_mod.draft(arquivo, url))
        ja_importados[arquivo.id] = inbox_mod.Imported(
            drive_id=arquivo.id,
            name=arquivo.name,
            path=f"{inbox_mod.MEDIA_SUBDIR}/{nome}",
            url=url,
            imported_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        print(f"  importado {arquivo.name} → {nome}")

    if rascunhos:
        # Rascunhos anteriores ainda não aprovados continuam valendo.
        anteriores = inbox_mod.load_drafts(args.drafts)
        inbox_mod.write_drafts(anteriores + rascunhos, args.drafts)

    if posts:
        # A fila do feed também é editada à mão (os candidatos da curadoria
        # entram por lá): lê antes de escrever, nunca substitui.
        anteriores = inbox_mod.load_drafts(inbox_mod.POSTS_PATH)
        inbox_mod.write_drafts(
            anteriores + posts,
            inbox_mod.POSTS_PATH,
            header=inbox_mod.POSTS_HEADER,
        )

    if rascunhos or posts or tortas:
        inbox_mod.save_imported(ja_importados, args.state_file)

    if args.report:
        with open(args.report, "w", encoding="utf-8") as handle:
            handle.write(
                inbox_mod.report_markdown(
                    importados,
                    recusados,
                    repetidos,
                    falhas,
                    orfas=orfas,
                    posts=posts,
                    tortas=tortas,
                )
            )

    write_summary(
        "### Caixa de entrada do Drive\n\n"
        f"- arquivos na pasta: {len(arquivos)}\n"
        f"- importados agora: {len(importados)} ({len(posts)} para o feed)\n"
        f"- recusados pelo formato: {len(recusados)}\n"
        f"- recusados por não serem 9:16: {len(tortas)}\n"
        f"- falharam no download: {len(falhas)}\n"
    )
    if falhas:
        alert(
            f"{len(falhas)} mídia(s) da pasta do Drive não baixaram",
            webhook=webhook,
            context={"falhas": [nome for nome, _ in falhas]},
        )
        return EXIT_FAIL
    # Recusa também é novidade: o workflow só abre a issue (e só commita o
    # registro) com código 0, e sem isso a foto barrada sumiria calada.
    return EXIT_OK if importados or tortas else EXIT_NOTHING


def cmd_rehost(args: argparse.Namespace) -> int:
    """Traz a mídia de um post para um endereço que a Graph API aceite ingerir."""
    access_token = env_str("IG_ACCESS_TOKEN")
    if not access_token:
        print("IG_ACCESS_TOKEN é obrigatório", file=sys.stderr)
        return EXIT_FAIL

    client = GraphClient(access_token, version=env_str("IG_GRAPH_VERSION", GRAPH_VERSION))
    try:
        caminho, url, tamanho = rehost_mod.rehost(
            client,
            args.media_id,
            nome=args.name,
            diretorio=args.dir,
            repo=args.repo or env_str("GITHUB_REPOSITORY"),
            branch=args.branch,
        )
    except rehost_mod.RehostError as exc:
        alert(str(exc), webhook=env_str("IG_ALERT_WEBHOOK"))
        return EXIT_FAIL

    print(f"mídia salva em {caminho} ({tamanho // 1024} KB)")
    if url:
        print(f"url pública: {url}")
    write_summary(
        "### Mídia rehospedada\n\n"
        f"- arquivo: `{caminho}` ({tamanho // 1024} KB)\n"
        f"- url: {url or '—'}\n\n"
        "Use essa url no item da fila. Lembre: o arquivo fica no histórico do "
        "repositório mesmo depois de apagado.\n"
    )
    return EXIT_OK


def cmd_curate(args: argparse.Namespace) -> int:
    access_token, ig_user_id = env_str("IG_ACCESS_TOKEN"), env_str("IG_USER_ID")
    if not (access_token and ig_user_id):
        print("IG_ACCESS_TOKEN e IG_USER_ID são obrigatórios", file=sys.stderr)
        return EXIT_FAIL

    client = GraphClient(access_token, version=env_str("IG_GRAPH_VERSION", GRAPH_VERSION))
    acervo, cursor = curadoria.load_catalog(args.catalog)
    print(f"catálogo local: {len(acervo)} posts (cursor: {cursor or 'início'})")

    since = None
    if args.since_days > 0:
        since = datetime.now(timezone.utc) - timedelta(days=args.since_days)
        cursor = None  # recorte por data sempre recomeça do post mais recente
        print(f"coletando só o que é posterior a {since.date().isoformat()}")

    try:
        novos, proximo = curadoria.collect_media(
            client,
            ig_user_id,
            max_pages=args.max_pages,
            cursor=cursor,
            since=since,
        )
    except GraphError as exc:
        alert(f"coleta do acervo falhou: {exc}", webhook=env_str("IG_ALERT_WEBHOOK"))
        return EXIT_FAIL
    print(f"coletados {len(novos)} posts nesta execução")

    if args.insights:
        for post in novos:
            if post.has_insights_support:
                post.insights = curadoria.fetch_insights(client, post)

    acervo = curadoria.merge_catalog(acervo, novos)
    curadoria.save_catalog(acervo, proximo, args.catalog)

    ranking = curadoria.score_catalog(acervo, comment_weight=args.comment_weight)

    # Campanha de urgência sai dos candidatos, mas fica na mediana da época:
    # ela fez parte daquele mês, e removê-la da base inflaria o resto.
    if args.no_exclusions:
        reciclaveis, excluidos = ranking, []
    else:
        termos = curadoria.load_exclusions(args.exclusions)
        reciclaveis, excluidos = curadoria.split_recyclable(
            ranking, curadoria.compile_exclusions(termos)
        )

    documento = curadoria.candidates_document(reciclaveis, top_n=args.top)
    falhas: list[tuple[str, str]] = []
    if args.rehost:
        documento, falhas = rehost_mod.rehost_candidates(
            client,
            documento,
            repo=args.repo or env_str("GITHUB_REPOSITORY"),
            branch=args.branch,
        )
        for media_id, motivo in falhas:
            print(f"  mídia {media_id} não rehospedada: {motivo}")

    caminho = curadoria.write_candidates_document(documento, path=args.candidates)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as handle:
            handle.write(
                curadoria.candidates_markdown(
                    documento, titulo=f"Top {len(documento)} do acervo"
                )
            )
        print(f"relatório escrito em {args.report}")
    print(f"{len(acervo)} posts no catálogo; top {args.top} escrito em {caminho}")
    if excluidos:
        print(f"{len(excluidos)} posts fora por serem campanha com data:")
        for item, termo in excluidos[:5]:
            print(f"  {item.post.timestamp.date()} score {item.score:.2f} — '{termo}'")

    restante = "backfill continua na próxima execução" if proximo else "backfill completo"
    write_summary(
        "### Curadoria\n\n"
        f"- posts no catálogo: {len(acervo)}\n"
        f"- coletados agora: {len(novos)}\n"
        f"- candidatos: `{caminho}` (top {args.top} de {len(reciclaveis)} recicláveis)\n"
        f"- fora por campanha com data: {len(excluidos)}\n"
        f"- {restante}\n"
    )
    return EXIT_OK


def log_token_validity(config: PublishConfig) -> None:
    """Dias restantes do token a cada publicação — expiração silenciosa mata tudo."""
    app_id, app_secret = env_str("META_APP_ID"), env_str("META_APP_SECRET")
    if not (app_id and app_secret):
        print("META_APP_ID/META_APP_SECRET ausentes — validade do token não checada")
        return
    try:
        info = token_info(config.access_token, app_id, app_secret)
    except (GraphError, OSError) as exc:
        print(f"validade do token não verificada: {exc}")
        return
    print(info.describe())
    dias = info.days_left()
    if not info.is_valid or (dias is not None and dias <= 7):
        alert(
            f"token do Instagram: {info.describe()}",
            webhook=config.alert_webhook,
            context={"days_left": dias},
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="poster", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def com_arquivos(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("--queue", default=queue_file.QUEUE_PATH, help="caminho da fila")
        p.add_argument("--state", default=state.STATE_PATH, help="caminho do estado")
        return p

    validate = com_arquivos(sub.add_parser("validate", help="valida a fila"))
    validate.add_argument("--media-type", default="", help="filtra por formato")
    validate.set_defaults(func=cmd_validate)

    publish = com_arquivos(sub.add_parser("publish", help="publica o próximo item"))
    publish.add_argument(
        "--dry-run", action="store_true", help="escolhe o item sem chamar a API"
    )
    publish.add_argument(
        "--media-type",
        default="",
        help="publica só este formato (REELS, STORIES, CAROUSEL, IMAGE)",
    )
    publish.add_argument(
        "--item", default="",
        help="publica este id da fila, mesmo já publicado (disparo manual)",
    )
    publish.add_argument("--falhas", default=falhas_mod.FALHAS_PATH)
    publish.add_argument(
        "--tentativas",
        type=int,
        default=4,
        help="quantos itens tentar antes de desistir da execução",
    )
    publish.add_argument(
        "--max-por-dia",
        type=int,
        default=0,
        help="não publica se o dia já tiver este tanto (0 = sem limite)",
    )
    publish.add_argument(
        "--janela",
        default="",
        help="só publica nesta faixa de hora de Brasília, ex. 12-24 (vazio = qualquer hora)",
    )
    publish.add_argument(
        "--espera-max-min",
        type=int,
        default=90,
        help="se a janela ainda não abriu, espera até este tanto de minutos",
    )
    publish.add_argument(
        "--repetir-apos-dias",
        type=int,
        default=0,
        help="sem item novo, repete o que saiu há pelo menos N dias (0 = nunca)",
    )
    publish.add_argument(
        "--metricas",
        default=metricas_stories.CSV_PATH,
        help="métricas dos stories, para escolher o que repetir",
    )
    publish.set_defaults(func=cmd_publish)

    token = sub.add_parser("token", help="mostra a validade do token")
    token.add_argument("--warn-days", type=int, default=7)
    token.set_defaults(func=cmd_token)

    refresh = sub.add_parser("refresh-token", help="renova o long-lived token")
    refresh.add_argument("--secret-repo", default="", help="owner/repo do secret")
    refresh.add_argument("--secret-name", default="IG_ACCESS_TOKEN")
    refresh.set_defaults(func=cmd_refresh_token)

    audience = sub.add_parser("audience", help="horas com mais seguidores online")
    audience.add_argument("--utc-offset", type=int, default=audiencia.BRT_OFFSET)
    audience.set_defaults(func=cmd_audience)

    story_metrics = sub.add_parser(
        "story-metrics", help="captura as métricas dos stories no ar"
    )
    story_metrics.add_argument("--csv", default=metricas_stories.CSV_PATH)
    story_metrics.add_argument("--curva", default=metricas_stories.CURVA_PATH)
    story_metrics.add_argument("--utc-offset", type=int, default=metricas_stories.BRT_OFFSET)
    story_metrics.add_argument("--metric", default="views", help="métrica do resumo")
    story_metrics.add_argument("--report", default="", help="resumo markdown neste caminho")
    story_metrics.set_defaults(func=cmd_story_metrics)

    reel_metrics = sub.add_parser(
        "reel-metrics", help="guarda as métricas dos Reels recentes"
    )
    reel_metrics.add_argument("--csv", default=metricas_reels.CSV_PATH)
    reel_metrics.add_argument("--curva", default=metricas_reels.CURVA_PATH)
    reel_metrics.add_argument("--state", default=state.STATE_PATH)
    reel_metrics.add_argument(
        "--janela-dias",
        type=int,
        default=metricas_reels.JANELA_DIAS,
        help="mede os Reels publicados nestes últimos dias",
    )
    reel_metrics.add_argument("--utc-offset", type=int, default=metricas_reels.BRT_OFFSET)
    reel_metrics.add_argument("--report", default="", help="resumo markdown neste caminho")
    reel_metrics.set_defaults(func=cmd_reel_metrics)

    watch = sub.add_parser(
        "watch-stories", help="avisa quando o dia passou sem o story esperado"
    )
    watch.add_argument("--state", default=state.STATE_PATH)
    watch.add_argument("--workflow", default=vigia.WORKFLOW_PATH)
    watch.add_argument("--utc-offset", type=int, default=vigia.BRT_OFFSET)
    watch.add_argument("--tolerancia", type=int, default=vigia.TOLERANCIA_MIN)
    watch.add_argument(
        "--simular",
        action="store_true",
        help="dispara o alarme de propósito, para testar o aviso",
    )

    conta = sub.add_parser(
        "account-metrics", help="guarda as métricas diárias da conta"
    )
    conta.add_argument("--arquivo", default=conta_mod.CSV_PATH)
    conta.add_argument(
        "--dias",
        type=int,
        default=7,
        help="janela pedida à API — janela maior conserta captura perdida",
    )
    conta.set_defaults(func=cmd_account_metrics)

    semanal = sub.add_parser("weekly-report", help="resume a semana numa issue")
    semanal.add_argument("--state", default=state.STATE_PATH)
    semanal.add_argument("--queue", default=inbox_mod.DRAFTS_PATH)
    semanal.add_argument("--metricas", default=metricas_stories.CSV_PATH)
    semanal.add_argument("--conta", default=conta_mod.CSV_PATH)
    semanal.add_argument("--dias", type=int, default=7)
    semanal.add_argument("--report", default="")
    semanal.add_argument("--title-file", default="")
    semanal.set_defaults(func=cmd_weekly_report)

    fila = sub.add_parser(
        "watch-queue", help="avisa quando a fila de stories está acabando"
    )
    fila.add_argument("--queue", default=inbox_mod.DRAFTS_PATH)
    fila.add_argument("--state", default=state.STATE_PATH)
    fila.add_argument("--minimo", type=int, default=vigia.MINIMO_NA_FILA)
    fila.add_argument("--report", default="")
    fila.add_argument("--title-file", default="")
    fila.add_argument(
        "--simular",
        action="store_true",
        help="dispara o alarme de propósito, para testar o aviso",
    )
    fila.set_defaults(func=cmd_watch_queue)
    watch.add_argument("--report", default="", help="corpo da issue neste caminho")
    watch.add_argument("--title-file", default="", help="título da issue neste caminho")
    watch.set_defaults(func=cmd_watch_stories)

    stories_cta = sub.add_parser(
        "stories-cta", help="grava na imagem o CTA escrito na fila de stories"
    )
    stories_cta.add_argument("--queue", default=inbox_mod.DRAFTS_PATH)
    stories_cta.add_argument("--raiz", default=REPO_ROOT, help="raiz deste repositório")
    stories_cta.add_argument("--repo", default="", help="owner/repo que serve as imagens")
    stories_cta.add_argument("--branch", default="main")
    stories_cta.add_argument(
        "--origem-local", default="",
        help="pasta com as fotos originais (pelo nome do arquivo), em vez de baixar",
    )
    stories_cta.add_argument("--forcar", action="store_true", help="gera tudo de novo")
    stories_cta.set_defaults(func=cmd_stories_cta)

    variante = sub.add_parser(
        "stories-variante",
        help="foto nova, editada e sem metadado, para cada story que já saiu",
    )
    variante.add_argument("--queue", default=inbox_mod.DRAFTS_PATH)
    variante.add_argument("--state", default=state.STATE_PATH)
    variante.add_argument("--raiz", default=REPO_ROOT, help="raiz deste repositório")
    variante.add_argument("--repo", default="", help="owner/repo que serve as imagens")
    variante.add_argument("--branch", default="main")
    variante.set_defaults(func=cmd_stories_variante)

    inbox = sub.add_parser("inbox", help="importa fotos novas da pasta do Drive")
    inbox.add_argument("--folder-id", default="", help="pasta do Drive (ou GDRIVE_FOLDER_ID)")
    inbox.add_argument("--media-dir", required=True, help="raiz do repositório de mídia")
    inbox.add_argument("--media-repo", required=True, help="owner/repo da mídia")
    inbox.add_argument("--branch", default="main")
    inbox.add_argument("--drafts", default=inbox_mod.DRAFTS_PATH)
    inbox.add_argument("--state-file", default=inbox_mod.IMPORTED_PATH)
    inbox.add_argument("--ignoradas", default=inbox_mod.IGNORADAS_PATH, help="subpastas puladas")
    inbox.add_argument("--report", default="", help="relatório markdown neste caminho")
    inbox.set_defaults(func=cmd_inbox)

    rehost = sub.add_parser("rehost", help="baixa a mídia de um post para o repositório")
    rehost.add_argument("--media-id", required=True, help="id da mídia no Instagram")
    rehost.add_argument("--name", default="", help="nome do arquivo (sem extensão)")
    rehost.add_argument("--dir", default=rehost_mod.MEDIA_DIR)
    rehost.add_argument("--repo", default="", help="owner/repo para montar a url pública")
    rehost.add_argument("--branch", default="main")
    rehost.set_defaults(func=cmd_rehost)

    curate = sub.add_parser("curate", help="ranqueia o acervo e gera candidatos")
    curate.add_argument("--max-pages", type=int, default=10, help="lotes por execução")
    curate.add_argument("--top", type=int, default=20, help="candidatos no arquivo")
    curate.add_argument(
        "--since-days",
        type=int,
        default=0,
        help="coletar só os últimos N dias (0 = acervo inteiro, com cursor)",
    )
    curate.add_argument("--comment-weight", type=float, default=curadoria.COMMENT_WEIGHT)
    curate.add_argument("--insights", action="store_true", help="busca insights (pós-jul/2024)")
    curate.add_argument("--catalog", default=curadoria.CATALOG_PATH)
    curate.add_argument(
        "--exclusions",
        default=curadoria.EXCLUSIONS_PATH,
        help="lista de termos que tiram o post dos candidatos",
    )
    curate.add_argument(
        "--no-exclusions",
        action="store_true",
        help="ranqueia tudo, inclusive campanha com data",
    )
    curate.add_argument("--candidates", default=curadoria.CANDIDATES_PATH)
    curate.add_argument(
        "--rehost",
        action="store_true",
        help="baixa a mídia dos candidatos e preenche url com o endereço público",
    )
    curate.add_argument("--repo", default="", help="owner/repo para a url pública")
    curate.add_argument(
        "--report", default="", help="escreve um relatório markdown neste caminho"
    )
    curate.add_argument("--branch", default="main")
    curate.set_defaults(func=cmd_curate)

    from .dm import cli as dm_cli

    dm_cli.registrar(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
