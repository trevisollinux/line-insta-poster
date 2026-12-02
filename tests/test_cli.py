"""A CLI é o que o workflow chama — os códigos de saída são contrato."""
import contextlib
import io
import json
import os
from unittest import mock
import tempfile
import unittest

from poster.cli import EXIT_FAIL, EXIT_NOTHING, EXIT_OK, main

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXEMPLO = os.path.join(RAIZ, "queue", "posts.example.yaml")
FILA = os.path.join(RAIZ, "queue", "posts.yaml")


class CliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.state = os.path.join(self.dir.name, "published.json")
        for chave in ("IG_USER_ID", "IG_ACCESS_TOKEN", "IG_DRY_RUN", "IG_SELECTION"):
            os.environ.pop(chave, None)

    def test_validate_aceita_o_exemplo_versionado(self):
        self.assertEqual(
            main(["validate", "--queue", EXEMPLO, "--state", self.state]), EXIT_OK
        )

    def test_validate_aceita_a_fila_do_repositorio(self):
        self.assertEqual(
            main(["validate", "--queue", FILA, "--state", self.state]), EXIT_OK
        )

    def test_validate_reprova_fila_quebrada(self):
        caminho = os.path.join(self.dir.name, "quebrada.yaml")
        with open(caminho, "w", encoding="utf-8") as handle:
            # legenda com preço e sem reviewed_price: a trava tem de pegar
            handle.write(
                "- id: a\n  url: https://x/a.jpg\n  caption: 'Bolsa R$ 890'\n"
            )

        self.assertEqual(
            main(["validate", "--queue", caminho, "--state", self.state]), EXIT_FAIL
        )

    def test_publish_dry_run_usa_a_fila_do_repositorio(self):
        """Só exige que a fila versionada seja publicável — vazia ou não."""
        codigo = main(["publish", "--dry-run", "--queue", FILA, "--state", self.state])

        self.assertIn(codigo, (EXIT_OK, EXIT_NOTHING))

    def test_publish_dry_run_nao_precisa_de_credencial(self):
        codigo = main(["publish", "--dry-run", "--queue", EXEMPLO, "--state", self.state])

        self.assertEqual(codigo, EXIT_OK)
        self.assertFalse(os.path.exists(self.state), "dry run não grava estado")

    def test_publish_sem_item_elegivel_sai_com_codigo_proprio(self):
        """Fila própria, não a do repositório: ela tem conteúdo real e muda."""
        vazia = os.path.join(self.dir.name, "vazia.yaml")
        with open(vazia, "w", encoding="utf-8") as handle:
            handle.write("# sem itens\n")

        codigo = main(["publish", "--dry-run", "--queue", vazia, "--state", self.state])

        self.assertEqual(codigo, EXIT_NOTHING)

    def test_publish_item_escolhido_sai_mesmo_ja_publicado(self):
        fila = os.path.join(self.dir.name, "fila.yaml")
        with open(fila, "w", encoding="utf-8") as handle:
            handle.write(
                "- id: a\n  media_type: STORIES\n  url: https://x/a.jpg\n"
                "- id: b\n  media_type: STORIES\n  url: https://x/b.jpg\n"
            )
        with open(self.state, "w", encoding="utf-8") as handle:
            json.dump({"published": [{
                "item_id": "b", "media_id": "1", "container_id": "c",
                "media_type": "STORIES", "published_at": "2026-11-01T12:00:00+00:00",
            }]}, handle)

        saida = io.StringIO()
        with contextlib.redirect_stdout(saida):
            codigo = main([
                "publish", "--dry-run", "--queue", fila, "--state", self.state, "--item", "b",
            ])

        self.assertEqual(codigo, EXIT_OK)
        self.assertIn("escolhido: b", saida.getvalue())

    def test_item_manual_so_sai_por_disparo_manual(self):
        fila = os.path.join(self.dir.name, "fila.yaml")
        with open(fila, "w", encoding="utf-8") as handle:
            handle.write(
                "- id: seq\n  media_type: STORIES\n  url: https://x/a.jpg\n  manual: true\n"
            )
        with contextlib.redirect_stdout(io.StringIO()):
            automatico = main(["publish", "--dry-run", "--queue", fila, "--state", self.state])
        saida = io.StringIO()
        with contextlib.redirect_stdout(saida):
            manual = main([
                "publish", "--dry-run", "--queue", fila, "--state", self.state, "--item", "seq",
            ])
        self.assertEqual(automatico, EXIT_NOTHING)
        self.assertEqual(manual, EXIT_OK)
        self.assertIn("escolhido: seq", saida.getvalue())

    def test_item_manual_nunca_repete(self):
        from datetime import datetime, timezone
        from poster import queue_file, repeticao, state

        itens = queue_file.parse_queue([
            {"id": "seq", "media_type": "STORIES", "url": "https://x/a.jpg", "manual": True}
        ])
        publicado = [state.PublishedEntry(
            "seq", "1", "c", "STORIES", "2026-01-01T12:00:00+00:00"
        )]
        escolha = repeticao.selecionar(
            itens, publicado, [], apos_dias=14,
            now=datetime(2026, 11, 1, tzinfo=timezone.utc),
        )
        self.assertIsNone(escolha.item)

    def test_publish_item_inexistente_falha(self):
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            codigo = main([
                "publish", "--dry-run", "--queue", EXEMPLO, "--state", self.state, "--item", "nao-existe",
            ])
        self.assertEqual(codigo, EXIT_FAIL)

    def test_publish_sem_credencial_falha_com_alerta(self):
        codigo = main(["publish", "--queue", EXEMPLO, "--state", self.state])

        self.assertEqual(codigo, EXIT_FAIL)


class MaxPorDiaTest(unittest.TestCase):
    """O limite diário separa "recuperar o que faltou" de "publicar mais um".

    Sem ele, a execução de recuperação vira um terceiro story diário, no pior
    horário do dia, sem ninguém ter pedido.
    """

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.state = os.path.join(self.dir.name, "published.json")
        # Fila própria, com item elegível de verdade. Apontar para a fila do
        # repositório faria o teste passar por ela estar vazia, e não pelo
        # limite — um verde que não prova nada.
        self.fila = os.path.join(self.dir.name, "stories.yaml")
        with open(self.fila, "w", encoding="utf-8") as handle:
            handle.write(
                "- id: teste-1\n"
                "  media_type: STORIES\n"
                "  url: https://media.example/foto.jpg\n"
            )

    def _estado(self, quantos):
        from datetime import datetime, timedelta, timezone

        agora = datetime.now(timezone(timedelta(hours=-3)))
        entradas = [
            {
                "item_id": f"ja-{n}",
                "media_id": f"m{n}",
                "container_id": "c",
                "media_type": "STORIES",
                "published_at": agora.astimezone(timezone.utc).isoformat(),
            }
            for n in range(quantos)
        ]
        with open(self.state, "w", encoding="utf-8") as handle:
            json.dump({"version": 1, "published": entradas}, handle)

    def _rodar(self, limite):
        saida = io.StringIO()
        with contextlib.redirect_stdout(saida):
            codigo = main([
                "publish", "--dry-run", "--queue", self.fila, "--state", self.state,
                "--media-type", "STORIES", "--max-por-dia", str(limite),
            ])
        return codigo, saida.getvalue()

    def test_dia_completo_nao_publica(self):
        self._estado(2)

        codigo, texto = self._rodar(2)

        self.assertEqual(codigo, EXIT_NOTHING)
        self.assertIn("nada a recuperar", texto)
        self.assertNotIn("escolhido:", texto)

    def test_dia_devendo_segue_em_frente(self):
        self._estado(1)

        codigo, texto = self._rodar(2)

        self.assertEqual(codigo, EXIT_OK)
        self.assertIn("recuperação: o dia tem 1 de 2", texto)
        self.assertIn("escolhido: teste-1", texto)

    def test_sem_limite_publica_como_sempre(self):
        self._estado(5)

        codigo, texto = self._rodar(0)

        self.assertEqual(codigo, EXIT_OK)
        self.assertNotIn("nada a recuperar", texto)


class JanelaDoPublishTest(unittest.TestCase):
    """`--janela 12-24`: story só sai de 12h à meia-noite de Brasília."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.state = os.path.join(self.dir.name, "published.json")
        self.fila = os.path.join(self.dir.name, "stories.yaml")
        with open(self.fila, "w", encoding="utf-8") as handle:
            handle.write(
                "- id: teste-1\n"
                "  media_type: STORIES\n"
                "  url: https://media.example/foto.jpg\n"
            )

    def _rodar(self, hora, minuto=0, *extra):
        from datetime import datetime as real, timedelta, timezone

        momento = real(2026, 12, 2, hora, minuto, tzinfo=timezone(timedelta(hours=-3)))

        class Relogio(real):
            @classmethod
            def now(cls, tz=None):
                return momento.astimezone(tz) if tz else momento.replace(tzinfo=None)

        saida = io.StringIO()
        with mock.patch("poster.cli.datetime", Relogio), \
                mock.patch("poster.cli._dormir") as dormir, \
                contextlib.redirect_stdout(saida):
            codigo = main([
                "publish", "--dry-run", "--queue", self.fila, "--state", self.state,
                "--media-type", "STORIES", "--janela", "12-24", *extra,
            ])
        return codigo, saida.getvalue(), dormir

    def test_dentro_da_janela_publica(self):
        codigo, texto, dormir = self._rodar(15, 30)

        self.assertEqual(codigo, EXIT_OK)
        self.assertIn("escolhido: teste-1", texto)
        dormir.assert_not_called()

    def test_depois_da_meia_noite_nao_publica(self):
        codigo, texto, _ = self._rodar(0, 40)

        self.assertEqual(codigo, EXIT_NOTHING)
        self.assertIn("não publico agora", texto)
        self.assertNotIn("escolhido:", texto)

    def test_pouco_antes_das_12h_espera_e_publica(self):
        codigo, texto, _ = self._rodar(11, 20)

        self.assertEqual(codigo, EXIT_OK)
        self.assertIn("espero 40 min", texto)
        self.assertIn("escolhido: teste-1", texto)

    def test_muito_antes_das_12h_desiste(self):
        codigo, texto, _ = self._rodar(9, 0)

        self.assertEqual(codigo, EXIT_NOTHING)
        self.assertIn("abre só em 180 min", texto)

    def test_espera_maxima_configuravel(self):
        codigo, _, _ = self._rodar(9, 0, "--espera-max-min", "200")

        self.assertEqual(codigo, EXIT_OK)


class FilaDeStoriesBase(unittest.TestCase):
    """Fila de três fotos de story e a publicação trocada por um dublê."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.state = os.path.join(self.dir.name, "published.json")
        self.falhas = os.path.join(self.dir.name, "falhas.json")
        self.fila = os.path.join(self.dir.name, "stories.yaml")
        with open(self.fila, "w", encoding="utf-8") as handle:
            for n in (1, 2, 3):
                handle.write(
                    f"- id: foto-{n}\n  media_type: STORIES\n"
                    f"  url: https://media.example/{n}.jpg\n"
                )
        # order, não weighted: com sorteio o teste passaria ou falharia
        # conforme a moeda, e um teste que às vezes passa não prova nada.
        for chave, valor in (
            ("IG_USER_ID", "1"), ("IG_ACCESS_TOKEN", "t"), ("IG_SELECTION", "order")
        ):
            os.environ[chave] = valor
            self.addCleanup(os.environ.pop, chave, None)
        os.environ.pop("IG_DRY_RUN", None)

    def _rodar(self, publicar, medir=lambda url: (1080, 1920)):
        # A medição da foto baixa da internet; aqui ela devolve 9:16 por
        # padrão para os testes que não são sobre proporção.
        saida = io.StringIO()
        with mock.patch("poster.cli.publish_item", side_effect=publicar), \
                mock.patch("poster.cli.proporcao.medir_url", side_effect=medir), \
                mock.patch("poster.cli.log_token_validity"), \
                contextlib.redirect_stdout(saida):
            codigo = main([
                "publish", "--queue", self.fila, "--state", self.state,
                "--falhas", self.falhas, "--media-type", "STORIES",
            ])
        return codigo, saida.getvalue()


class PulaItemQueFalhaTest(FilaDeStoriesBase):
    """Em 23/09 três fotos seguidas eram recusadas pela Meta e o dia ficou sem
    story: a execução desistia na primeira. Agora ela tenta a próxima."""

    def test_falha_na_primeira_e_publica_a_seguinte(self):
        from poster.publisher import PublishError, PublishOutcome
        from datetime import datetime, timezone

        def publicar(cliente, ig_user_id, item, **kwargs):
            if item.id == "foto-1":
                raise PublishError("item 'foto-1' não publicado: HTTP 400 subcode 2207006")
            return PublishOutcome(
                item_id=item.id, media_id="m", container_id="c",
                media_type="STORIES", published_at=datetime.now(timezone.utc),
            )

        codigo, texto = self._rodar(publicar)

        self.assertEqual(codigo, EXIT_OK)
        self.assertIn("escolhido: foto-2", texto)
        with open(self.state, encoding="utf-8") as handle:
            self.assertEqual(json.load(handle)["published"][0]["item_id"], "foto-2")

    def test_a_falha_fica_registrada_para_a_proxima_execucao(self):
        """Sem o registro, a execução seguinte escolheria a mesma foto — que é
        exatamente como a fila travou."""
        from poster.publisher import PublishError

        def publicar(cliente, ig_user_id, item, **kwargs):
            raise PublishError(f"item '{item.id}' não publicado: recusado")

        codigo, _ = self._rodar(publicar)

        self.assertEqual(codigo, EXIT_FAIL)
        with open(self.falhas, encoding="utf-8") as handle:
            registros = json.load(handle)["falhas"]
        self.assertEqual(sorted(registros), ["foto-1", "foto-2", "foto-3"])
        self.assertEqual(registros["foto-1"]["tentativas"], 1)


class PulaFotoTortaTest(FilaDeStoriesBase):
    """A API aceita foto fora de 9:16 e estica em silêncio — não há falha para
    a memória de falhas pegar. A checagem vem antes de publicar."""

    def _publicar_ok(self, cliente, ig_user_id, item, **kwargs):
        from datetime import datetime, timezone
        from poster.publisher import PublishOutcome

        return PublishOutcome(
            item_id=item.id, media_id="m", container_id="c",
            media_type="STORIES", published_at=datetime.now(timezone.utc),
        )

    def _rodar_medindo(self, medir):
        publicados = []

        def publicar(cliente, ig_user_id, item, **kwargs):
            publicados.append(item.id)
            return self._publicar_ok(cliente, ig_user_id, item, **kwargs)

        with mock.patch("poster.cli.alert") as alerta:
            codigo, texto = self._rodar(publicar, medir)
        return codigo, texto, publicados, alerta

    def test_foto_torta_nao_vai_ao_ar_e_a_seguinte_sai(self):
        def medir(url):
            return (2688, 4119) if url.endswith("/1.jpg") else (1080, 1920)

        codigo, texto, publicados, alerta = self._rodar_medindo(medir)

        self.assertEqual(codigo, EXIT_OK)
        self.assertEqual(publicados, ["foto-2"])
        self.assertIn("2688x4119", texto)
        alerta.assert_called_once()
        self.assertIn("foto-1", alerta.call_args.args[0])

    def test_foto_torta_sai_da_rotacao_de_uma_vez(self):
        """Esperar três falhas seria publicar três fotos esticadas."""
        from poster import falhas as falhas_mod

        def medir(url):
            return (2688, 4119) if url.endswith("/1.jpg") else (1080, 1920)

        self._rodar_medindo(medir)

        registros = falhas_mod.carregar(self.falhas)
        self.assertTrue(falhas_mod.em_quarentena(registros["foto-1"]))
        self.assertIn("foto-1", falhas_mod.bloqueados(registros))

    def test_sem_conseguir_medir_publica_mesmo_assim(self):
        from poster.proporcao import ProporcaoError

        def medir(url):
            raise ProporcaoError("sem rede")

        codigo, texto, publicados, alerta = self._rodar_medindo(medir)

        self.assertEqual(codigo, EXIT_OK)
        self.assertEqual(publicados, ["foto-1"])
        self.assertIn("não consegui medir", texto)
        alerta.assert_not_called()

    def test_video_de_story_nao_e_medido(self):
        with open(self.fila, "w", encoding="utf-8") as handle:
            handle.write("- id: video-1\n  media_type: STORIES\n"
                         "  url: https://media.example/1.mp4\n")

        def medir(url):
            raise AssertionError("vídeo não deveria ser medido")

        codigo, _, publicados, _ = self._rodar_medindo(medir)

        self.assertEqual(codigo, EXIT_OK)
        self.assertEqual(publicados, ["video-1"])


if __name__ == "__main__":
    unittest.main()
