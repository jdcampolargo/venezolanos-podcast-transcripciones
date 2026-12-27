#!/usr/bin/env python3
"""Sincroniza el archivo desde las páginas públicas de VenezolanosPodcast.com."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

if __package__:
    from .validar_archivo import read_episodes, validate_archive
else:
    from validar_archivo import read_episodes, validate_archive


ARCHIVE_URL = "https://www.venezolanospodcast.com/for-ai.json"
MINIMUM_TRANSCRIPTS = 300
USER_AGENT = (
    "venezolanos-podcast-transcripciones-sync/1.0 "
    "(https://github.com/jdcampolargo/venezolanos-podcast-transcripciones)"
)
GENERATED_DIRECTORIES = ("episodios", "indice", "datos")
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class MixedBuildError(RuntimeError):
    """The public site was served from multiple builds during one crawl."""


class NextDataParser(HTMLParser):
    """Extrae el JSON del script __NEXT_DATA__ sin dependencias externas."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._inside = False
        self._parts: list[str] = []

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        if tag == "script" and dict(attrs).get("id") == "__NEXT_DATA__":
            self._inside = True

    def handle_data(self, data: str) -> None:
        if self._inside:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._inside:
            self._inside = False

    @property
    def text(self) -> str:
        return "".join(self._parts)


def fetch_bytes(url: str, attempts: int = 4, timeout: int = 45) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json,text/html;q=0.9,*/*;q=0.8",
            "User-Agent": USER_AGENT,
        },
    )
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            last_error = error
            if attempt < attempts:
                time.sleep(min(2**attempt, 8))
    raise RuntimeError(f"No se pudo recuperar {url}: {last_error}")


def fetch_json(url: str) -> dict[str, Any]:
    try:
        return json.loads(fetch_bytes(url).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError(f"JSON inválido en {url}: {error}") from error


def normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def transcript_body(blocks: Any, slug: str) -> str:
    if not isinstance(blocks, list) or not blocks:
        raise RuntimeError(f"{slug}: la página no contiene bloques de transcripción")

    rendered: list[str] = []
    paragraph_count = 0
    for position, block in enumerate(blocks, start=1):
        if not isinstance(block, dict):
            raise RuntimeError(f"{slug}: bloque {position} no es un objeto")
        kind = block.get("type")
        text = normalize_text(block.get("text"))
        if not text:
            raise RuntimeError(f"{slug}: bloque {position} vacío")
        if kind == "heading":
            rendered.append(f"## {text}")
        elif kind == "paragraph":
            rendered.append(text)
            paragraph_count += 1
        else:
            raise RuntimeError(f"{slug}: tipo de bloque desconocido: {kind!r}")

    body = "\n\n".join(rendered).strip() + "\n"
    if paragraph_count == 0 or len(body.split()) < 50:
        raise RuntimeError(f"{slug}: transcripción inesperadamente corta")
    return body


def extract_episode_page(record: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    slug = record.get("slug")
    url = record.get("canonicalUrl")
    if not isinstance(slug, str) or not SLUG_PATTERN.fullmatch(slug):
        raise RuntimeError(f"Slug inválido en el manifiesto: {slug!r}")
    if not isinstance(url, str) or not url.endswith(f"/episodios/{slug}"):
        raise RuntimeError(f"{slug}: URL canónica inválida")

    html = fetch_bytes(url).decode("utf-8")
    parser = NextDataParser()
    parser.feed(html)
    if not parser.text:
        raise RuntimeError(f"{slug}: falta __NEXT_DATA__")

    try:
        data = json.loads(parser.text)
        page_props = data["props"]["pageProps"]
        episode = page_props["episode"]
        blocks = page_props["transcript"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise RuntimeError(f"{slug}: datos de página inválidos: {error}") from error

    build_id = data.get("buildId")
    if not isinstance(build_id, str) or not build_id:
        raise RuntimeError(f"{slug}: falta el identificador de compilación de la página")
    if episode.get("slug") != slug:
        raise RuntimeError(
            f"{slug}: la página devolvió otro episodio: {episode.get('slug')!r}"
        )
    if normalize_text(episode.get("title")) != normalize_text(record.get("title")):
        raise RuntimeError(f"{slug}: el título difiere entre el índice y la página")

    body = transcript_body(blocks, slug)
    published = str(record.get("publishedAt") or "")
    try:
        published_date = datetime.fromisoformat(
            published.replace("Z", "+00:00")
        ).date().isoformat()
    except ValueError as error:
        raise RuntimeError(f"{slug}: fecha inválida: {published!r}") from error

    topics = episode.get("topics") or []
    if not isinstance(topics, list):
        raise RuntimeError(f"{slug}: temas inválidos")
    topic_slugs = [topic.get("slug") for topic in topics if isinstance(topic, dict)]
    if topic_slugs != record.get("topicSlugs"):
        raise RuntimeError(f"{slug}: los temas difieren entre el índice y la página")

    sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()
    if "transcriptSha256" in record and record["transcriptSha256"] != sha256:
        raise RuntimeError(f"{slug}: la huella de la página difiere de la del manifiesto")
    return build_id, {
        "slug": slug,
        "titulo": normalize_text(record.get("title")),
        "descripcion": normalize_text(record.get("description")),
        "fecha_publicacion": published_date,
        "url_canonica": url,
        "url_spotify": "" if episode.get("video") else str(episode.get("link") or ""),
        **({"url_youtube": str(episode["link"])} if episode.get("video") else {}),
        "url_audio": str(episode.get("audioUrl") or ""),
        "serie": normalize_text(episode.get("series")),
        "serie_slug": str(record.get("collectionSlug") or episode.get("seriesSlug") or ""),
        "temas": [
            {
                "slug": str(topic.get("slug") or ""),
                "nombre": normalize_text(topic.get("name")),
            }
            for topic in topics
            if isinstance(topic, dict)
        ],
        "palabras": len(body.split()),
        "sha256_transcripcion": sha256,
        "_body": body,
    }


def extract_episode(record: dict[str, Any]) -> dict[str, Any]:
    return extract_episode_page(record)[1]


def yaml_scalar(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def episode_markdown(episode: dict[str, Any]) -> str:
    topic_slugs = [topic["slug"] for topic in episode["temas"]]
    lines = [
        "---",
        f"titulo: {yaml_scalar(episode['titulo'])}",
        f"slug: {yaml_scalar(episode['slug'])}",
        f"fecha_publicacion: {yaml_scalar(episode['fecha_publicacion'])}",
        'programa: "Venezolanos"',
        'presentador: "Rafael Arráiz Lucca"',
        'idioma: "es-VE"',
        f"descripcion: {yaml_scalar(episode['descripcion'])}",
        f"serie: {yaml_scalar(episode['serie'])}",
        f"serie_slug: {yaml_scalar(episode['serie_slug'])}",
        f"temas: {yaml_scalar(topic_slugs)}",
        f"url_canonica: {yaml_scalar(episode['url_canonica'])}",
        f"url_spotify: {yaml_scalar(episode['url_spotify'])}",
        *([f"url_youtube: {yaml_scalar(episode['url_youtube'])}"] if episode.get("url_youtube") else []),
        f"url_audio: {yaml_scalar(episode['url_audio'])}",
        f"palabras: {episode['palabras']}",
        f"sha256_transcripcion: {yaml_scalar(episode['sha256_transcripcion'])}",
        "---",
        "",
        f"# {episode['titulo']}",
        "",
        "## Transcripción",
        "",
        episode["_body"].rstrip(),
        "",
    ]
    return "\n".join(lines)


def markdown_link(text: str) -> str:
    return text.replace("[", r"\[").replace("]", r"\]")


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def build_generated_tree(
    root: Path,
    archive: dict[str, Any],
    episodes: list[dict[str, Any]],
    source_url: str,
) -> None:
    episode_root = root / "episodios"
    index_root = root / "indice"
    data_root = root / "datos"
    for directory in (episode_root, index_root / "temas", data_root):
        directory.mkdir(parents=True, exist_ok=True)

    for episode in episodes:
        write_text(
            episode_root / episode["slug"] / "transcripcion.md",
            episode_markdown(episode),
        )

    episode_lines = [
        "# Todos los episodios con transcripción",
        "",
        f"Total: **{len(episodes)}**.",
        "",
    ]
    for episode in episodes:
        title = markdown_link(episode["titulo"])
        episode_lines.append(
            f"- [{title}](../episodios/{episode['slug']}/transcripcion.md)"
            f" — {episode['fecha_publicacion']}"
        )
    write_text(index_root / "episodios.md", "\n".join(episode_lines) + "\n")

    by_series: dict[str, list[dict[str, Any]]] = {}
    for episode in episodes:
        series = episode["serie"] or "Sin serie"
        by_series.setdefault(series, []).append(episode)

    positions = {
        item["slug"]: item["collectionPosition"]
        for item in archive.get("episodes", [])
        if isinstance(item, dict) and isinstance(item.get("collectionPosition"), int)
    }
    series_lines = ["# Series", ""]
    for series, members in sorted(
        by_series.items(), key=lambda item: (-len(item[1]), item[0].casefold())
    ):
        series_lines.extend([f"## {series}", "", f"{len(members)} episodios.", ""])
        # Episodes preserved only in the archive follow the active sequence.
        for episode in sorted(members, key=lambda entry: positions.get(entry["slug"], float("inf"))):
            title = markdown_link(episode["titulo"])
            series_lines.append(
                f"- [{title}](../episodios/{episode['slug']}/transcripcion.md)"
                f" — {episode['fecha_publicacion']}"
            )
        series_lines.append("")
    write_text(index_root / "series.md", "\n".join(series_lines))

    episodes_by_topic: dict[str, list[dict[str, Any]]] = {}
    for episode in episodes:
        for topic in episode["temas"]:
            episodes_by_topic.setdefault(topic["slug"], []).append(episode)

    topic_lines: list[str] = []
    for topic in archive.get("topics", []):
        slug = topic.get("slug")
        members = episodes_by_topic.get(slug, [])
        if not isinstance(slug, str) or not SLUG_PATTERN.fullmatch(slug):
            raise RuntimeError(f"Slug de tema inválido: {slug!r}")
        if not members:
            continue
        title = normalize_text(topic.get("name"))
        topic_lines.append(
            f"- [{markdown_link(title)}](temas/{slug}.md) — "
            f"{len(members)} transcripciones"
        )
        page_lines = [
            f"# {title}",
            "",
            normalize_text(topic.get("description")),
            "",
            f"[Explorar este tema en VenezolanosPodcast.com]({topic.get('url')})",
            "",
            f"## {len(members)} transcripciones",
            "",
        ]
        for episode in members:
            episode_title = markdown_link(episode["titulo"])
            page_lines.append(
                f"- [{episode_title}]"
                f"(../../episodios/{episode['slug']}/transcripcion.md)"
                f" — {episode['fecha_publicacion']}"
            )
        write_text(
            index_root / "temas" / f"{slug}.md", "\n".join(page_lines) + "\n"
        )

    index_lines = [
        "# Índice del archivo",
        "",
        f"Este repositorio contiene **{len(episodes)} transcripciones publicadas** "
        "de Venezolanos.",
        "",
        "## Entradas",
        "",
        "- [Todos los episodios](episodios.md)",
        "- [Series](series.md)",
        "- [Catálogo JSON](../datos/archivo.json)",
        "",
        "## Temas",
        "",
        *topic_lines,
        "",
    ]
    write_text(index_root / "README.md", "\n".join(index_lines))

    public_episodes = []
    for episode in episodes:
        public_episodes.append(
            {key: value for key, value in episode.items() if key != "_body"}
        )
    payload = {
        "schema_version": 1,
        "programa": "Venezolanos",
        "presentador": "Rafael Arráiz Lucca",
        "idioma": "es-VE",
        "sitio": "https://www.venezolanospodcast.com",
        "fuente_indice": source_url,
        "cantidad_transcripciones": len(public_episodes),
        "episodios": public_episodes,
    }
    write_text(
        data_root / "archivo.json",
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
    )


def load_existing_episodes(root: Path) -> list[dict[str, Any]]:
    """Load the current archive so a partial public index cannot delete history."""
    path = root / "datos" / "archivo.json"
    if not path.exists():
        if any((root / name).exists() for name in GENERATED_DIRECTORIES):
            raise RuntimeError("Falta el catálogo del archivo existente")
        return []
    return read_episodes(root, 0)


def merge_with_existing(
    source_episodes: list[dict[str, Any]],
    existing_episodes: list[dict[str, Any]],
    allow_decrease: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Prefer fresh public records while preserving source-orphaned history."""
    if allow_decrease:
        return list(source_episodes), 0

    source_slugs = {episode["slug"] for episode in source_episodes}
    historical = [
        episode for episode in existing_episodes if episode["slug"] not in source_slugs
    ]
    return [*source_episodes, *historical], len(historical)


def replace_generated_directories(root: Path, generated: Path) -> None:
    backup = generated / ".backup"
    backup.mkdir()
    installed: list[str] = []
    backed_up: list[str] = []
    try:
        for name in GENERATED_DIRECTORIES:
            destination = root / name
            previous = backup / name
            if destination.exists():
                os.replace(destination, previous)
                backed_up.append(name)
            os.replace(generated / name, destination)
            installed.append(name)
    except Exception:
        for name in reversed(installed):
            destination = root / name
            if destination.exists():
                shutil.rmtree(destination)
        for name in reversed(backed_up):
            previous = backup / name
            if previous.exists():
                destination = root / name
                if not destination.exists():
                    os.replace(previous, destination)
        raise


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Sincroniza transcripciones desde la web pública."
    )
    parser.add_argument("--archive-url", default=ARCHIVE_URL)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--minimum", type=int, default=MINIMUM_TRANSCRIPTS)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument(
        "--allow-decrease",
        action="store_true",
        help=(
            "Permite una poda deliberada de episodios que ya no aparecen en la "
            "fuente pública. Por defecto el archivo es aditivo."
        ),
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    root = args.root.resolve()
    existing_episodes = load_existing_episodes(root)
    archive = fetch_json(args.archive_url)
    records = [
        record
        for record in archive.get("episodes", [])
        if isinstance(record, dict) and record.get("hasTranscript")
    ]
    announced = archive.get("counts", {}).get("transcripts")
    if announced != len(records):
        raise RuntimeError(
            f"El manifiesto anuncia {announced} transcripciones, pero enumera "
            f"{len(records)}"
        )
    if len(records) < args.minimum:
        raise RuntimeError(
            f"Solo se encontraron {len(records)} transcripciones; mínimo: "
            f"{args.minimum}"
        )

    print(f"Recuperando {len(records)} transcripciones públicas…", flush=True)
    episodes: list[dict[str, Any]] = []
    builds: set[str] = set()
    failures: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as executor:
        futures = {executor.submit(extract_episode_page, record): record for record in records}
        for position, future in enumerate(as_completed(futures), start=1):
            record = futures[future]
            try:
                build_id, episode = future.result()
                builds.add(build_id)
                episodes.append(episode)
            except Exception as error:
                failures.append(f"{record.get('slug')}: {error}")
            if position % 25 == 0 or position == len(records):
                print(f"  {position}/{len(records)} páginas revisadas", flush=True)

    if failures:
        sample = "\n".join(f"  - {failure}" for failure in failures[:20])
        raise RuntimeError(
            f"Fallaron {len(failures)} episodios; no se modificó el archivo:\n{sample}"
        )

    if len(builds) > 1:
        raise MixedBuildError("Las páginas proceden de compilaciones distintas.")

    previous = {episode["slug"]: episode for episode in existing_episodes}
    public_slugs = {episode["slug"] for episode in episodes}
    new_count = len(public_slugs - previous.keys())
    changed = [
        episode for episode in episodes
        if episode["slug"] in previous and episode != previous[episode["slug"]]
    ]
    body_changes = sum(
        episode["sha256_transcripcion"] != previous[episode["slug"]]["sha256_transcripcion"]
        for episode in changed
    )
    episodes, preserved_count = merge_with_existing(
        episodes, existing_episodes, args.allow_decrease
    )
    previous_count = len(existing_episodes)
    if previous_count and len(episodes) < previous_count and not args.allow_decrease:
        raise RuntimeError(
            f"El total bajaría de {previous_count} a {len(episodes)} después de "
            "preservar el archivo histórico. Revise la fuente antes de continuar."
        )
    if preserved_count:
        print(
            f"Conservando {preserved_count} transcripciones históricas que ya no "
            "aparecen en el índice público: " + ", ".join(sorted(previous.keys() - public_slugs)),
            flush=True,
        )

    episodes.sort(
        key=lambda episode: (episode["fecha_publicacion"], episode["slug"]),
        reverse=True,
    )
    slugs = [episode["slug"] for episode in episodes]
    if len(slugs) != len(set(slugs)):
        raise RuntimeError("La fuente contiene slugs duplicados")

    temporary = Path(tempfile.mkdtemp(prefix=".sync-", dir=root))
    try:
        build_generated_tree(temporary, archive, episodes, args.archive_url)
        count, _ = validate_archive(temporary, len(episodes))
        if count != len(episodes):
            raise RuntimeError("El catálogo generado no coincide con los episodios recuperados")
        replace_generated_directories(root, temporary)
    finally:
        shutil.rmtree(temporary, ignore_errors=True)

    summary = (
        f"Archivo sincronizado: {len(episodes)} transcripciones "
        f"({len(records)} públicas, {preserved_count} históricas preservadas). "
        f"Nuevas: {new_count}. Cuerpos actualizados: {body_changes}. "
        f"Solo metadatos: {len(changed) - body_changes}."
    )
    print(summary)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_path, "a", encoding="utf-8") as stream:
            print(summary, file=stream)
    return 0


def sync_with_build_retry() -> int:
    for delay in (15, 30):
        try:
            return main()
        except MixedBuildError:
            print(f"El sitio cambió durante la descarga. Nuevo intento en {delay} s.", file=sys.stderr, flush=True)
            time.sleep(delay)
    return main()


if __name__ == "__main__":
    raise SystemExit(sync_with_build_retry())
