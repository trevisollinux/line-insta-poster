"""Variante nova da foto de story a cada repetição.

Repetir um story é repetir o MESMO arquivo: mesmos bytes, mesmo metadado
(EXIF com câmera, data, às vezes GPS). O Instagram reconhece conteúdo
republicado, e o jeito manual de contornar era abrir a foto, dar uma editada
mínima e exportar de novo — o que tira o metadado e gera um arquivo diferente.
Isso dependia de alguém lembrar, e esquecia.

Aqui o robô faz o mesmo sozinho: depois que um story sai, a foto dele ganha
uma variante nova, que é o que vai ao ar na próxima repetição.

A edição é pequena de propósito — ninguém deve notar diferença na tela:

- recorte de 1% a 2,5% em posição sorteada, voltando ao tamanho original;
- brilho, contraste e saturação variando até ±3%;
- reexportado em JPEG sem EXIF, sem XMP e sem miniatura embutida.

O sorteio é semeado por item e geração: rodar de novo dá o mesmo arquivo, e
duas gerações do mesmo item nunca saem iguais.

A base de cada variante é sempre a foto de antes da primeira variante
(`variante_de`), nunca a variante anterior: editar em cima de edição
acumularia recorte e perda de JPEG a cada repetição.

Vídeo fica de fora: reencodar vídeo no runner é outro problema, e os stories
em vídeo são poucos.
"""
from __future__ import annotations

import hashlib
import io
import os
import random
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from PIL import Image, ImageEnhance, ImageOps

from .queue_file import looks_like_video
from .state import PublishedEntry, last_published_at

DESTINO_SUBDIR = "media/stories-variantes"

RECORTE_MIN, RECORTE_MAX = 0.01, 0.025
AJUSTE_MAX = 0.03


class VarianteError(ValueError):
    """Não deu para gerar a variante — nada foi gravado."""


def gerar(origem: bytes, semente: str) -> bytes:
    """Bytes da foto → bytes de uma variante quase idêntica, sem metadado."""
    try:
        foto = Image.open(io.BytesIO(origem))
        foto.load()
    except Exception as exc:  # Pillow levanta tipos variados
        raise VarianteError(f"não consegui abrir a imagem: {exc}") from exc

    rng = random.Random(hashlib.sha256(semente.encode("utf-8")).digest())
    # Gira conforme o EXIF ANTES de descartá-lo: sem isso, foto de celular
    # deitada sairia de lado.
    foto = ImageOps.exif_transpose(foto).convert("RGB")
    largura, altura = foto.size

    corte = rng.uniform(RECORTE_MIN, RECORTE_MAX)
    dx, dy = round(largura * corte), round(altura * corte)
    x0, y0 = rng.randint(0, dx), rng.randint(0, dy)
    foto = foto.crop((x0, y0, largura - (dx - x0), altura - (dy - y0)))
    foto = foto.resize((largura, altura), Image.Resampling.LANCZOS)

    for ajuste in (ImageEnhance.Brightness, ImageEnhance.Contrast, ImageEnhance.Color):
        foto = ajuste(foto).enhance(1 + rng.uniform(-AJUSTE_MAX, AJUSTE_MAX))

    # Imagem nova, sem `info`: garante que nada do arquivo de origem (exif,
    # icc, xmp, comentário) pegue carona no save.
    limpa = Image.new("RGB", foto.size)
    limpa.paste(foto)
    saida = io.BytesIO()
    limpa.save(saida, "JPEG", quality=rng.randint(90, 93), optimize=True, progressive=True)
    return saida.getvalue()


def _caminho_variante(item: dict, raiz: str) -> str:
    """Arquivo local da variante que o item usa hoje, se for nossa."""
    url = str(item.get("url") or "")
    if f"/{DESTINO_SUBDIR}/" not in url or not item.get("variante_de"):
        return ""
    return os.path.join(raiz, DESTINO_SUBDIR, url.rsplit("/", 1)[1])


def base_do_item(item: dict, raiz: str) -> str:
    """URL da foto de onde a próxima variante sai."""
    if _caminho_variante(item, raiz):
        return str(item["variante_de"])
    return str(item.get("url") or "")


def precisa_renovar(item: dict, published: list[PublishedEntry]) -> bool:
    """O arquivo atual já foi ao ar? Então a próxima vez precisa de outro."""
    if str(item.get("media_type") or "").upper() != "STORIES":
        return False
    if looks_like_video(str(item.get("url") or "")):
        return False
    saiu = last_published_at(published, str(item.get("id") or ""))
    if saiu is None:
        return False
    gerada = item.get("variante_em")
    if not gerada:
        return True
    gerada_em = datetime.fromisoformat(str(gerada).replace("Z", "+00:00"))
    return saiu > gerada_em


@dataclass(frozen=True)
class Resultado:
    geradas: list[str]
    falhas: list[str]


def aplicar(
    itens: list[dict],
    published: list[PublishedEntry],
    *,
    ler_origem: Callable[[str], bytes],
    raiz: str,
    repo: str,
    branch: str = "main",
    agora: datetime,
) -> Resultado:
    """Troca a `url` de cada story já publicado por uma variante nova.

    Mexe nos dicionários no lugar. O item ganha `variante_de` (a foto base),
    `variante_em` (quando foi gerada) e `variante_n` (geração). O nome do
    arquivo muda a cada geração — o jsDelivr guarda caminho de `@main` em
    cache, e regravar no mesmo nome serviria a variante velha.
    """
    from .rehost import public_url

    geradas: list[str] = []
    falhas: list[str] = []
    destino_dir = os.path.join(raiz, DESTINO_SUBDIR)

    for item in itens:
        if not precisa_renovar(item, published):
            continue
        item_id = str(item.get("id") or "")
        base = base_do_item(item, raiz)
        geracao = int(item.get("variante_n") or 0) + 1
        try:
            imagem = gerar(ler_origem(base), f"{item_id}\x1f{base}\x1f{geracao}")
        except Exception as exc:  # um item ruim não para os outros
            falhas.append(f"{item_id}: {exc}")
            continue

        marca = hashlib.sha256(imagem).hexdigest()[:10]
        nome = f"{item_id}-v{geracao}-{marca}.jpg"
        os.makedirs(destino_dir, exist_ok=True)
        with open(os.path.join(destino_dir, nome), "wb") as handle:
            handle.write(imagem)
        anterior = _caminho_variante(item, raiz)
        if anterior and os.path.exists(anterior) and os.path.basename(anterior) != nome:
            os.remove(anterior)

        item["url"] = public_url(repo, branch, f"{DESTINO_SUBDIR}/{nome}")
        item["variante_de"] = base
        item["variante_em"] = agora.isoformat(timespec="seconds")
        item["variante_n"] = geracao
        geradas.append(item_id)

    return Resultado(geradas, falhas)
