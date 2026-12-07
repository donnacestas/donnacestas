"""Mantem os catalogos do site iguais aos do Google Drive.

A Marina edita o catalogo no Canva e sobe a nova versao no Drive, sempre
pelo mesmo arquivo ("Gerenciar versoes"), entao o ID nunca muda. Este
script confere se o arquivo do Drive mudou e, se mudou, comprime e grava
em catalogos/ para o site servir.

Por que comprimir: o Canva exporta as fotos embutidas como PNG, que e o
formato errado para foto. O catalogo de Natal saia com 21 MB, peso que
faz o cliente desistir de abrir no 4G. Reescritas em JPEG, as mesmas
paginas ficam perto de 1,5 MB, com o texto do PDF preservado.

Por que conferir antes de baixar: o robo roda a cada 5 minutos, e o Drive
limita downloads de arquivo publico. Baixar os dois catalogos a cada
rodada seria ~8 GB por dia do mesmo arquivo, e quando o Google detecta
isso ele bloqueia o arquivo por 24 horas para todo mundo, inclusive para
quem abre o link da Marina no WhatsApp. Entao cada rodada faz so um HEAD
(data de modificacao e tamanho, zero bytes transferidos) e o download
acontece apenas quando o arquivo de fato mudou.

Uso:
  python scripts/atualiza_catalogos.py             confere e, se mudou, publica
  python scripts/atualiza_catalogos.py --conferir  so responde se algo mudou
                                                   (nao baixa nem precisa do PyMuPDF)

Roda sozinho pelo GitHub Actions (.github/workflows/catalogos.yml).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ESTADO = os.path.join(RAIZ, "scripts", "catalogos.lock.json")

# Arquivos no Drive da Marina (compartilhados como "qualquer pessoa com o
# link"). O ID se mantem enquanto ela usar "Gerenciar versoes" em vez de
# apagar e subir de novo.
CATALOGOS = [
    {
        "nome": "Catalogo de Natal 2026",
        "drive_id": "1q1Gx_A3SQjUsv5xFzoaZ_1DBFFyDm3lm",
        "destino": "catalogos/catalogo-natal-2026.pdf",
    },
    {
        "nome": "Catalogo completo",
        "drive_id": "1gOI6LUHYa0lFTV8fn848qB_TQKpmEyd0",
        "destino": "catalogos/catalogo-donna-cestas.pdf",
    },
]

# Compressao: mesma receita usada quando os catalogos entraram no site.
DPI_LIMITE = 160
DPI_ALVO = 150
QUALIDADE = 72

# Guarda-corpo: nunca publicar um PDF que o site nao consiga servir bem.
MAX_MB = 8

TENTATIVAS = 3
AGENTE = "donnacestas-bot"


class FalhaTemporaria(Exception):
    """Rede instavel: nao e motivo para acusar erro, so tentar de novo depois."""


class FalhaGrave(Exception):
    """Algo que exige uma pessoa: link revogado, permissao trocada, PDF quebrado."""


def url_drive(drive_id: str) -> str:
    return f"https://drive.usercontent.google.com/download?id={drive_id}&export=download"


def pede(drive_id: str, metodo: str):
    """Faz a requisicao ao Drive com novas tentativas. Devolve (cabecalhos, corpo)."""
    pedido = urllib.request.Request(
        url_drive(drive_id), method=metodo, headers={"User-Agent": AGENTE}
    )

    ultimo_erro = None
    for tentativa in range(1, TENTATIVAS + 1):
        try:
            with urllib.request.urlopen(pedido, timeout=120) as resposta:
                corpo = resposta.read() if metodo == "GET" else b""
                return resposta.headers, corpo
        except urllib.error.HTTPError as erro:
            # 404/403 = o arquivo sumiu ou deixou de ser publico. Isso nao
            # se resolve sozinho: tem que avisar.
            if erro.code in (401, 403, 404, 410):
                raise FalhaGrave(
                    f"o Drive respondeu {erro.code}. O arquivo foi apagado, "
                    "trocado por um novo (ID diferente) ou deixou de estar "
                    "compartilhado como 'qualquer pessoa com o link'."
                ) from erro
            ultimo_erro = erro
        except Exception as erro:  # rede, timeout, 5xx
            ultimo_erro = erro

        if tentativa < TENTATIVAS:
            time.sleep(5 * tentativa)

    raise FalhaTemporaria(f"nao consegui falar com o Drive: {ultimo_erro}")


def consulta_drive(drive_id: str) -> dict:
    """Data de modificacao e tamanho do arquivo, sem baixar nada."""
    cabecalhos, _ = pede(drive_id, "HEAD")
    tipo = (cabecalhos.get("Content-Type") or "").lower()
    if "text/html" in tipo:
        # Pagina de aviso do Drive no lugar do arquivo (ex.: bloqueio por
        # excesso de downloads, ou link que deixou de ser publico).
        raise FalhaGrave(
            "o Drive devolveu uma pagina em vez do arquivo. Confira se ele "
            "continua compartilhado por link."
        )
    return {
        "modificado_drive": cabecalhos.get("Last-Modified") or "",
        "bytes_origem": int(cabecalhos.get("Content-Length") or 0),
    }


def mudou_no_drive(atual: dict, anterior: dict) -> bool:
    if not anterior:
        return True
    if not atual["modificado_drive"] and not atual["bytes_origem"]:
        # O Drive nao informou nada: sem como saber, entao nao arrisca
        # um download a cada rodada. Fica para a proxima.
        return False
    return (
        atual["modificado_drive"] != anterior.get("modificado_drive")
        or atual["bytes_origem"] != anterior.get("bytes_origem")
    )


def baixa_do_drive(drive_id: str) -> bytes:
    _, dados = pede(drive_id, "GET")
    if not dados.startswith(b"%PDF"):
        raise FalhaGrave(
            "o Drive devolveu algo que nao e um PDF. Confira se o arquivo "
            "continua compartilhado por link."
        )
    return dados


def comprime(dados: bytes) -> bytes:
    import fitz  # PyMuPDF: so e necessario quando ha o que publicar

    doc = fitz.open(stream=dados, filetype="pdf")
    if doc.page_count == 0:
        raise FalhaGrave("o PDF do Drive veio sem paginas.")

    doc.rewrite_images(
        dpi_threshold=DPI_LIMITE, dpi_target=DPI_ALVO, quality=QUALIDADE
    )
    doc.subset_fonts()

    saida = io.BytesIO()
    doc.save(saida, garbage=4, deflate=True, clean=True)
    paginas_origem = doc.page_count
    doc.close()

    final = saida.getvalue()

    # Confere que o resultado abre e manteve todas as paginas antes de
    # deixar ele chegar ao site.
    conferencia = fitz.open(stream=final, filetype="pdf")
    paginas_final = conferencia.page_count
    conferencia.close()

    if paginas_final != paginas_origem:
        raise FalhaGrave(
            f"a compressao mudou o numero de paginas ({paginas_origem} -> {paginas_final})."
        )

    if len(final) > MAX_MB * 1024 * 1024:
        raise FalhaGrave(
            f"mesmo comprimido o arquivo ficou com {len(final) / 1e6:.1f} MB, "
            f"acima do limite de {MAX_MB} MB."
        )

    return final


def le_estado() -> dict:
    try:
        with open(ESTADO, encoding="utf-8") as arquivo:
            return json.load(arquivo)
    except (OSError, ValueError):
        return {}


def grava_estado(estado: dict) -> None:
    os.makedirs(os.path.dirname(ESTADO), exist_ok=True)
    with open(ESTADO, "w", encoding="utf-8", newline="\n") as arquivo:
        json.dump(estado, arquivo, ensure_ascii=False, indent=2, sort_keys=True)
        arquivo.write("\n")


def saida_actions(chave: str, valor: bool) -> None:
    caminho = os.environ.get("GITHUB_OUTPUT")
    if caminho:
        with open(caminho, "a", encoding="utf-8") as arquivo:
            arquivo.write(f"{chave}={'true' if valor else 'false'}\n")


def main() -> int:
    so_conferir = "--conferir" in sys.argv[1:]
    estado = le_estado()
    graves: list[str] = []
    pendentes = False
    mudou = False

    for catalogo in CATALOGOS:
        nome = catalogo["nome"]
        destino = os.path.join(RAIZ, catalogo["destino"])
        anterior = estado.get(catalogo["destino"], {})

        try:
            atual = consulta_drive(catalogo["drive_id"])
        except FalhaTemporaria as erro:
            print(f"[--] {nome}: {erro} (tento de novo na proxima rodada)")
            continue
        except FalhaGrave as erro:
            print(f"[!!] {nome}: {erro}")
            graves.append(f"{nome}: {erro}")
            continue

        if not mudou_no_drive(atual, anterior) and os.path.exists(destino):
            print(f"[--] {nome}: sem mudanca no Drive")
            continue

        pendentes = True
        if so_conferir:
            print(f"[>>] {nome}: mudou no Drive")
            continue

        try:
            original = baixa_do_drive(catalogo["drive_id"])
            assinatura = hashlib.sha256(original).hexdigest()

            # A data mudou mas o conteudo e o mesmo (ex.: ela renomeou o
            # arquivo): registra a data nova e nao republica.
            if anterior.get("sha256_origem") == assinatura and os.path.exists(destino):
                estado[catalogo["destino"]] = {**anterior, **atual}
                mudou = True
                print(f"[--] {nome}: data mudou no Drive, conteudo igual")
                continue

            final = comprime(original)
        except FalhaTemporaria as erro:
            print(f"[--] {nome}: {erro} (tento de novo na proxima rodada)")
            continue
        except FalhaGrave as erro:
            print(f"[!!] {nome}: {erro}")
            graves.append(f"{nome}: {erro}")
            continue

        os.makedirs(os.path.dirname(destino), exist_ok=True)
        with open(destino, "wb") as arquivo:
            arquivo.write(final)

        estado[catalogo["destino"]] = {
            "drive_id": catalogo["drive_id"],
            "sha256_origem": assinatura,
            "bytes_origem": len(original),
            "bytes_publicado": len(final),
            "modificado_drive": atual["modificado_drive"],
        }
        mudou = True

        print(
            f"[ok] {nome}: atualizado "
            f"({len(original) / 1e6:.1f} MB no Drive -> {len(final) / 1e6:.1f} MB no site)"
        )

    if mudou:
        grava_estado(estado)

    saida_actions("precisa", pendentes)
    saida_actions("mudou", mudou)

    if graves:
        print("\nPrecisa de alguem olhando:")
        for item in graves:
            print(f"  - {item}")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
