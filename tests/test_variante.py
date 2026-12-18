import io
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from PIL import Image

from tests.support import FakeClient  # noqa: F401  (garante o sys.path do pacote)

from poster import variante
from poster.state import PublishedEntry

AGORA = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
REPO = "dono/repo"


def foto_com_exif(largura=300, altura=500) -> bytes:
    imagem = Image.new("RGB", (largura, altura), (180, 120, 90))
    for x in range(0, largura, 10):
        for y in range(0, altura, 10):
            imagem.putpixel((x, y), (x % 255, y % 255, 40))
    exif = Image.Exif()
    exif[0x010F] = "Fabricante"  # Make
    exif[0x0132] = "2026:08:12 08:35:23"  # DateTime
    saida = io.BytesIO()
    imagem.save(saida, "JPEG", exif=exif, quality=95)
    return saida.getvalue()


def saiu(item_id, quando):
    return PublishedEntry(
        item_id=item_id, media_id="m", container_id="c", media_type="STORIES",
        published_at=quando.isoformat(),
    )


class GerarTest(unittest.TestCase):
    def test_tira_o_metadado_e_mantem_o_tamanho(self):
        origem = foto_com_exif()
        nova = Image.open(io.BytesIO(variante.gerar(origem, "a")))

        self.assertEqual(nova.size, (300, 500))
        self.assertEqual(len(nova.getexif()), 0)
        self.assertNotIn("exif", nova.info)
        self.assertNotIn("icc_profile", nova.info)

    def test_arquivo_diferente_a_cada_geracao_e_igual_ao_repetir(self):
        origem = foto_com_exif()

        self.assertNotEqual(origem, variante.gerar(origem, "a"))
        self.assertNotEqual(variante.gerar(origem, "a"), variante.gerar(origem, "b"))
        self.assertEqual(variante.gerar(origem, "a"), variante.gerar(origem, "a"))

    def test_imagem_invalida_vira_erro_proprio(self):
        with self.assertRaises(variante.VarianteError):
            variante.gerar(b"nao e imagem", "a")


class AplicarTest(unittest.TestCase):
    def setUp(self):
        self.raiz = tempfile.mkdtemp()
        self.origem = foto_com_exif()
        self.lidas = []

    def ler(self, url):
        self.lidas.append(url)
        return self.origem

    def rodar(self, itens, publicados, agora=AGORA):
        return variante.aplicar(
            itens, publicados, ler_origem=self.ler, raiz=self.raiz, repo=REPO, agora=agora
        )

    def item(self, **extra):
        return {"id": "s1", "media_type": "STORIES", "url": "https://x/foto.jpg", **extra}

    def test_story_que_nao_saiu_fica_como_esta(self):
        item = self.item()

        resultado = self.rodar([item], [])

        self.assertEqual(resultado.geradas, [])
        self.assertEqual(item["url"], "https://x/foto.jpg")

    def test_story_que_saiu_ganha_variante(self):
        item = self.item()

        resultado = self.rodar([item], [saiu("s1", AGORA - timedelta(hours=1))])

        self.assertEqual(resultado.geradas, ["s1"])
        self.assertIn("/media/stories-variantes/s1-v1-", item["url"])
        self.assertEqual(item["variante_de"], "https://x/foto.jpg")
        self.assertEqual(item["variante_n"], 1)
        arquivo = os.path.join(self.raiz, "media/stories-variantes", item["url"].rsplit("/", 1)[1])
        self.assertTrue(os.path.exists(arquivo))

    def test_nao_gera_de_novo_sem_publicacao_nova(self):
        item = self.item()
        self.rodar([item], [saiu("s1", AGORA - timedelta(hours=1))])

        resultado = self.rodar([item], [saiu("s1", AGORA - timedelta(hours=1))],
                               agora=AGORA + timedelta(hours=1))

        self.assertEqual(resultado.geradas, [])

    def test_repeticao_parte_da_foto_base_e_apaga_a_variante_velha(self):
        item = self.item()
        self.rodar([item], [saiu("s1", AGORA - timedelta(hours=1))])
        primeira = os.path.join(self.raiz, "media/stories-variantes", item["url"].rsplit("/", 1)[1])

        depois = AGORA + timedelta(days=21)
        self.rodar([item], [saiu("s1", AGORA - timedelta(hours=1)), saiu("s1", depois)],
                   agora=depois + timedelta(minutes=5))

        self.assertEqual(item["variante_n"], 2)
        self.assertEqual(self.lidas, ["https://x/foto.jpg", "https://x/foto.jpg"])
        self.assertFalse(os.path.exists(primeira))
        self.assertIn("/s1-v2-", item["url"])

    def test_video_fica_de_fora(self):
        item = self.item(url="https://x/video.mp4")

        resultado = self.rodar([item], [saiu("s1", AGORA - timedelta(hours=1))])

        self.assertEqual(resultado.geradas, [])

    def test_falha_de_um_item_nao_para_os_outros(self):
        ruim = self.item(id="ruim")
        bom = self.item(id="bom")

        def ler(url):
            if ruim.get("url") == url and not self.lidas:
                self.lidas.append(url)
                raise OSError("404")
            return self.origem

        resultado = variante.aplicar(
            [ruim, bom],
            [saiu("ruim", AGORA - timedelta(hours=1)), saiu("bom", AGORA - timedelta(hours=1))],
            ler_origem=ler, raiz=self.raiz, repo=REPO, agora=AGORA,
        )

        self.assertEqual(resultado.geradas, ["bom"])
        self.assertEqual(len(resultado.falhas), 1)


class CtaComVarianteTest(unittest.TestCase):
    """CTA mexe na `url`; a variante velha não pode sobrar apontando errado."""

    def test_retirar_o_cta_solta_a_variante(self):
        from poster import cta

        raiz = tempfile.mkdtemp()
        item = {
            "id": "s1", "media_type": "STORIES", "url": "https://x/cta.jpg",
            "url_original": "https://x/foto.jpg",
        }
        variante.aplicar(
            [item], [saiu("s1", AGORA - timedelta(hours=1))],
            ler_origem=lambda _: foto_com_exif(), raiz=raiz, repo=REPO, agora=AGORA,
        )
        arquivo = os.path.join(raiz, "media/stories-variantes", item["url"].rsplit("/", 1)[1])
        self.assertTrue(os.path.exists(arquivo))

        cta.aplicar([item], ler_origem=lambda _: b"", raiz=raiz, repo=REPO)

        self.assertEqual(item["url"], "https://x/foto.jpg")
        self.assertNotIn("variante_de", item)
        self.assertFalse(os.path.exists(arquivo))


if __name__ == "__main__":
    unittest.main()
