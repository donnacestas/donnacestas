"""Mantem os catalogos do site iguais aos do Google Drive.

A Marina edita o catalogo no Canva e sobe a nova versao no Drive, sempre
pelo mesmo arquivo ("Gerenciar versoes"), entao o ID nunca muda. Este
script confere se o arquivo do Drive mudou e, se mudou, comprime e grava
em catalogos/ para o site servir.

Por que comprimir: o Canva exporta as fotos embutidas como PNG, que e o
formato errado para foto. O catalogo de Natal saia com 21 MB, peso que
faz o cliente desistir de abrir no 4G. Reescritas em JPEG, as mesmas
paginas ficam perto de 1,5 MB, com o texto do PDF preservado.

Roda sozinho pelo GitHub Actions (.github/workflows/catalogos.yml) e
tambem na mao: python scripts/atualiza_catalogos.py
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

import fitz  # PyMuPDF

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ESTADO = os.path.join(RAIZ, "scripts", "catalogos.lock.json")

# Arquivos no Drive da Marina (compartilhados como "qualquer pessoa com o
# link"). O ID se mantem enquanto ela usar "Gerenciar versoes" em vez de
# apagar e subir de novo.
CATALOGOS = [
    {
        "nome": "Catálogo de Natal 2026",
        "drive_id": "1q1Gx_A3SQjUsv5xFzoaZ_1DBFFyDm3lm",
        "destino": "catalogos/catalogo-natal-2026.pdf",
    },
    {
        "nome": "Catálogo completo",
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


class FalhaTemporaria(Exception):
    """Rede instavel: nao e motivo para acusar erro, so tentar de novo depois."""


class FalhaGrave(Exception):
    """Algo que exige uma pessoa: link revogado, permissao trocada, PDF quebrado."""


def baixa_do_drive(drive_id: str) -> bytes:
    url = f"https://drive.usercontent.google.com/download?id={drive_id}&export=download"
    pedido = urllib.request.Request(url, headers={"User-Agent": "donnacestas-bot"})

    ultimo_erro = None
    for tentativa in range(1, TENTATIVAS + 1):
        try:
            with urllib.request.urlopen(pedido, timeout=120) as resposta:
                dados = resposta.read()
            break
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
    else:
        raise FalhaTemporaria(f"nao consegui baixar do Drive: {ultimo_erro}")

    if not dados.startswith(b"%PDF"):
        # Em geral e a pagina de aviso do Drive, nao o arquivo.
        raise FalhaGrave(
            "o Drive devolveu algo que nao e um PDF. Confira se o arquivo "
            "continua compartilhado por link."
        )

    return dados


def comprime(dados: bytes) -> bytes:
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


def main() -> int:
    estado = le_estado()
    mudou = False
    graves: list[str] = []
    temporarias: list[str] = []

    for catalogo in CATALOGOS:
        nome = catalogo["nome"]
        destino = os.path.join(RAIZ, catalogo["destino"])
        anterior = estado.get(catalogo["destino"], {})

        try:
            original = baixa_do_drive(catalogo["drive_id"])
        except FalhaTemporaria as erro:
            print(f"[--] {nome}: {erro} (tento de novo na proxima rodada)")
            temporarias.append(f"{nome}: {erro}")
            continue
        except FalhaGrave as erro:
            print(f"[!!] {nome}: {erro}")
            graves.append(f"{nome}: {erro}")
            continue

        assinatura = hashlib.sha256(original).hexdigest()

        if anterior.get("sha256_origem") == assinatura and os.path.exists(destino):
            print(f"[--] {nome}: sem mudanca no Drive")
            continue

        try:
            final = comprime(original)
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
        }
        mudou = True

        print(
            f"[ok] {nome}: atualizado "
            f"({len(original) / 1e6:.1f} MB no Drive -> {len(final) / 1e6:.1f} MB no site)"
        )

    if mudou:
        grava_estado(estado)

    # Para o workflow saber se precisa commitar.
    saida_gh = os.environ.get("GITHUB_OUTPUT")
    if saida_gh:
        with open(saida_gh, "a", encoding="utf-8") as arquivo:
            arquivo.write(f"mudou={'true' if mudou else 'false'}\n")

    if graves:
        print("\nPrecisa de alguem olhando:")
        for item in graves:
            print(f"  - {item}")
        return 1

    if temporarias and not mudou:
        # Falha de rede nao vira alarme: a proxima rodada e em 5 minutos.
        print("\nSo instabilidade de rede; nada a fazer.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
