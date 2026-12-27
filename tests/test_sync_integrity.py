import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import sincronizar_desde_web as sync
from scripts.validar_archivo import validate_archive


class SyncIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.slug = "una-historia"
        self.body = "Una historia. " * 30
        self.digest = hashlib.sha256((self.body.strip() + "\n").encode()).hexdigest()
        self.record = self.source_record(self.slug)
        self.manifest = {"counts": {"transcripts": 1}, "episodes": [self.record], "topics": []}

    def source_record(self, slug):
        return {
            "slug": slug,
            "title": slug.capitalize(),
            "hasTranscript": True,
            "canonicalUrl": f"https://www.venezolanospodcast.com/episodios/{slug}",
            "publishedAt": "2026-01-01",
            "topicSlugs": [],
        }

    def page(self, url, build_id="abc"):
        slug = url.rsplit("/", 1)[1]
        props = {
            "episode": {"slug": slug, "title": slug.capitalize(), "topics": []},
            "transcript": [{"type": "paragraph", "text": self.body}],
        }
        data = {"props": {"pageProps": props}, "buildId": build_id}
        return f'<script id="__NEXT_DATA__">{json.dumps(data)}</script>'.encode()

    def run_sync(self, page=None):
        with (
            patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": ""}),
            patch("sys.stdout", new_callable=io.StringIO),
            patch.object(sync, "fetch_json", return_value=self.manifest),
            patch.object(sync, "fetch_bytes", side_effect=page or self.page),
            patch("sys.argv", ["sync", "--root", str(self.root), "--minimum", "1"]),
        ):
            self.assertEqual(sync.main(), 0)

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_legacy_manifest_and_matching_digest_produce_identical_archives(self):
        self.run_sync()
        previous = self.snapshot()
        self.record["transcriptSha256"] = self.digest
        self.run_sync()
        self.assertEqual(self.snapshot(), previous)

    def test_mismatched_digest_does_not_publish(self):
        self.run_sync()
        previous = self.snapshot()
        self.record["transcriptSha256"] = "0" * 64
        with self.assertRaisesRegex(RuntimeError, "huella de la página"):
            self.run_sync()
        self.assertEqual(self.snapshot(), previous)

    def test_mixed_builds_do_not_publish(self):
        self.run_sync()
        previous = self.snapshot()
        self.manifest["episodes"].append(self.source_record("nuevo"))
        self.manifest["counts"]["transcripts"] = 2
        with self.assertRaisesRegex(sync.MixedBuildError, "compilaciones distintas"):
            self.run_sync(page=lambda url: self.page(url, build_id=url.rsplit("/", 1)[1]))
        self.assertEqual(self.snapshot(), previous)

    def test_cli_retries_a_fresh_crawl_only_after_a_mixed_build(self):
        changing = sync.MixedBuildError("mixed")
        with (
            patch.object(sync, "main", side_effect=[changing, changing, 0]) as crawl,
            patch.object(sync.time, "sleep") as wait,
            patch("sys.stderr", new_callable=io.StringIO),
        ):
            self.assertEqual(sync.sync_with_build_retry(), 0)
            self.assertEqual(crawl.call_count, 3)
            self.assertEqual([call.args for call in wait.call_args_list], [(15,), (30,)])

        with (
            patch.object(sync, "main", side_effect=RuntimeError("bad digest")) as crawl,
            patch.object(sync.time, "sleep") as wait,
        ):
            with self.assertRaisesRegex(RuntimeError, "bad digest"):
                sync.sync_with_build_retry()
            crawl.assert_called_once()
            wait.assert_not_called()

    def test_orphan_on_disk_stops_before_fetching_any_pages(self):
        self.run_sync()
        path = self.root / "episodios" / "historico" / "transcripcion.md"
        path.parent.mkdir()
        path.write_text("texto preservado")
        previous = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "árbol tiene 2 archivos"):
            self.run_sync(page=lambda url: self.fail("contactó la fuente"))
        self.assertEqual(self.snapshot(), previous)

    def test_missing_catalog_cannot_bootstrap_over_an_existing_tree(self):
        (self.root / "episodios").mkdir()
        with self.assertRaisesRegex(RuntimeError, "Falta el catálogo"):
            self.run_sync()

    def test_invalid_new_indexes_preserve_existing_directories(self):
        self.run_sync()
        previous = self.snapshot()
        generate = sync.build_generated_tree

        def broken_indexes(root, *args):
            generate(root, *args)
            (root / "indice" / "episodios.md").write_text("# Índice vacío\n")

        with patch.object(sync, "build_generated_tree", side_effect=broken_indexes):
            with self.assertRaisesRegex(RuntimeError, "enlazar cada episodio"):
                self.run_sync()
        self.assertEqual(self.snapshot(), previous)

    def test_interrupted_install_restores_all_previous_directories(self):
        self.run_sync()
        previous = self.snapshot()
        self.record["description"] = "Descripción nueva"
        replace = sync.os.replace

        def fail_install(src, dest):
            if src.name == "indice" and src.parent.name.startswith(".sync-"):
                raise OSError("fallo simulado")
            return replace(src, dest)

        with patch.object(sync.os, "replace", side_effect=fail_install):
            with self.assertRaisesRegex(OSError, "fallo simulado"):
                self.run_sync()
        self.assertEqual(self.snapshot(), previous)

    def test_frontmatter_digest_matches_catalog(self):
        self.run_sync()
        path = self.root / "episodios" / self.slug / "transcripcion.md"
        path.write_text(path.read_text().replace(self.digest, "0" * 64))
        with self.assertRaisesRegex(RuntimeError, "sha256_transcripcion"):
            validate_archive(self.root, 1)

    def test_youtube_source_and_editorial_collection(self):
        self.record["collectionSlug"] = "venezuela-en-perspectiva"
        url = "https://www.youtube.com/watch?v=abcdefghijk"

        def page(source):
            return self.page(source).replace(
                b'"topics": []',
                json.dumps({"topics": [], "series": "Venezuela en perspectiva",
                            "video": "abcdefghijk", "link": url}).encode()[1:-1],
            )

        self.run_sync(page)
        episode = json.loads((self.root / "datos/archivo.json").read_text())["episodios"][0]
        self.assertEqual(episode["url_spotify"], "")
        self.assertEqual(episode["url_youtube"], url)
        self.assertEqual(episode["serie_slug"], "venezuela-en-perspectiva")
        md = self.root / "episodios" / self.slug / "transcripcion.md"
        self.assertIn(f'url_youtube: "{url}"', md.read_text())

    def test_series_index_follows_website_order_on_same_day(self):
        self.record["collectionPosition"] = 1
        other = self.source_record("zeta")
        other["collectionPosition"] = 2
        self.manifest["counts"]["transcripts"] = 2
        self.manifest["episodes"].append(other)
        self.run_sync()
        index = (self.root / "indice/series.md").read_text()
        self.assertLess(index.index("/una-historia/"), index.index("/zeta/"))
