import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'Apps/MacApp/Runtime'))
from conversation_store import ProductStore, collect_deliverable_attachments, strip_delivery_directives


class DeliverableAttachmentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / 'workspace'
        self.ticket = self.root / 'ticket'
        self.ticket.mkdir(parents=True)

    def file(self, name, contents):
        path = self.ticket / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def collect(self, text, **options):
        return collect_deliverable_attachments(text, allowed_roots=[self.root], extra_dirs=[self.ticket], **options)

    def test_explicit_media_and_office_files_preserve_original_bytes(self):
        types = {
            '研究 封面.WEBP': ('image', 'image/webp'),
            '动画.gif': ('image', 'image/gif'),
            'photo.heic': ('image', 'image/heic'),
            '手稿.PDF': ('document', 'application/pdf'),
            'report.docx': ('document', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'),
            'numbers.xlsx': ('document', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
            'slides.pptx': ('document', 'application/vnd.openxmlformats-officedocument.presentationml.presentation'),
            'sources.zip': ('document', 'application/zip'),
            'episode.mp3': ('document', 'audio/mpeg'),
            'demo.mp4': ('document', 'video/mp4'),
        }
        for name, (kind, mime) in types.items():
            with self.subTest(name=name):
                payload = b'\x00\xff' + name.encode()
                self.file(name, payload)
                [item] = self.collect(f'附件：[下载](<{name}>)')
                self.assertEqual((item['name'], item['kind'], item['media_type']), (name, kind, mime))
                self.assertEqual(item['byte_count'], len(payload))
                self.assertEqual(base64.b64decode(item['data'], validate=True), payload)
                self.assertNotIn('text', item)

    def test_legacy_auto_scan_and_text_delivery(self):
        self.file('overview.md', b'# overview')
        self.file('chart.png', b'\x89PNG\r\n\x1a\n')
        self.file('internal.zip', b'not requested')
        self.file('table.tsv', b'left\tright\n1\t2\n')
        self.assertEqual([item['name'] for item in self.collect('好了')], ['overview.md', 'chart.png'])
        items = self.collect('附件：`table.tsv`\n附件：[下载](table.tsv)')
        self.assertEqual([item['name'] for item in items], ['table.tsv'])
        self.assertEqual(items[0]['text'], 'left\tright\n1\t2\n')
        _, chart = self.collect('好了')
        self.assertEqual(chart['preview'], chart['data'])

    def test_exact_declaration_never_falls_back_to_same_named_file(self):
        self.file('draft/report.md', b'Draft')
        self.file('final/report.md', b'Final')
        errors = []
        self.assertIsNone(self.collect('附件：`missing/report.md`', delivery_errors=errors))
        self.assertIn('找不到唯一', errors[0])
        errors.clear()
        [result] = self.collect('附件：[下载](final/report.md)\n附件：`absent.md`\n附件：`missing.md`', delivery_errors=errors)
        self.assertEqual(result['text'], 'Final')
        self.assertEqual(len(errors), 2)
        self.assertIn('absent.md', errors[0])
        self.assertIn('missing.md', errors[1])
        errors.clear()
        self.assertIsNone(self.collect('交付完成', delivery_errors=errors))
        self.assertIn('同名附件', errors[0])
        self.assertIsNone(self.collect('附件：report.md'))

    def test_legacy_oversize_and_invalid_text_have_visible_failures(self):
        self.file('manual.html', b'large!')
        self.file('notes.md', b'\xff')
        errors = []
        self.assertIsNone(self.collect('交付完成', max_text_bytes=5, delivery_errors=errors))
        self.assertTrue(any('manual.html' in error and '大小上限' in error for error in errors))
        self.assertTrue(any('notes.md' in error and 'UTF-8' in error for error in errors))

    def test_legacy_exact_path_in_workspace_with_spaces_disables_scan(self):
        root = self.root / 'Application Support'
        ticket = root / 'project'
        ticket.mkdir(parents=True)
        (ticket / 'report.md').write_text('current')
        (ticket / 'draft.md').write_text('draft')
        options = dict(allowed_roots=[root], extra_dirs=[ticket])
        [item] = collect_deliverable_attachments(f"结果 {ticket / 'report.md'}。", **options)
        self.assertEqual(item['text'], 'current')
        self.assertIsNone(collect_deliverable_attachments(f"结果 `{ticket / 'final/report.md'}`", **options))

    def test_malformed_delivery_is_visible_and_never_selects_another_file(self):
        self.file('report.md', b'draft')
        for line in ('附件：report.md', '附件 ：[下载](<final/report.md>', '-\t附件：`final/report.md'):
            with self.subTest(line=line):
                errors = []
                self.assertIsNone(self.collect(line, delivery_errors=errors))
                self.assertIn('未发送', errors[0])
                self.assertEqual(strip_delivery_directives('完成\n' + line), '完成')

    def test_transport_directives_are_not_chat_links(self):
        fenced = '```text\n附件：`example.pdf`\n```'
        self.assertEqual(strip_delivery_directives(f'结果如下\n附件：`/Users/example/private.pdf`\n{fenced}'), f'结果如下\n{fenced}')

    def test_reference_boundaries_and_containment(self):
        self.file('report.pdf', b'pdf')
        self.file('report.pdf.exe', b'executable')
        self.file('.private/secret.pdf', b'secret')
        self.file('active.svg', b'<svg/>')
        outside = self.root.parent / 'outside.pdf'
        outside.write_bytes(b'private')
        (self.ticket / 'mirror.pdf').symlink_to(outside)
        rejected = ['下载 report.pdf。', '[report.pdf](https://example.com/report.pdf)',
                    '附件：[report.pdf](https://example.com/report.pdf)',
                    '附件：`report.pdf.exe`', '附件：`../outside.pdf`', '附件：`active.svg`',
                    '附件：`.private/secret.pdf`', '附件：`mirror.pdf`', f'附件：`{outside}`',
                    '```text\n附件：`report.pdf`\n```']
        for text in rejected:
            with self.subTest(text=text):
                self.assertIsNone(self.collect(text))
        [item] = self.collect('- 附件：[下载](report.pdf)')
        self.assertEqual(item['name'], 'report.pdf')
        absolute = self.file('report.pdf 终稿.pdf', b'pdf')
        [item] = self.collect(f'附件：`{absolute}`')
        self.assertEqual(item['name'], absolute.name)

    def test_legacy_documents_in_delivery_lines_warn_when_too_large(self):
        self.file('notes.txt', b'test')
        errors = []
        self.assertIsNone(self.collect('附件：[下载](notes.txt)', max_text_bytes=3, delivery_errors=errors))
        self.assertIn('文本附件超过', errors[0])
        self.assertIsNone(self.collect('[notes.txt](https://example.com/notes.txt)'))

    def test_explicit_references_are_scoped_to_one_delivery_directory(self):
        other = self.root / 'other'
        other.mkdir()
        (other / 'report.pdf').write_bytes(b'another ticket')
        self.file('report.pdf', b'this ticket')
        self.assertIsNone(self.collect(f'附件：`{other / "report.pdf"}`'))
        errors = []
        items = collect_deliverable_attachments('附件：`report.pdf`', allowed_roots=[self.root],
                                                extra_dirs=[self.ticket, other], delivery_errors=errors)
        self.assertIsNone(items)
        self.assertIn('找不到唯一', errors[0])

    def test_archive_remains_downloadable_after_original_is_removed(self):
        archive = self.ticket / 'result.zip'
        with ZipFile(archive, 'w') as stream:
            stream.writestr('result.txt', 'deliverable')
        expected = archive.read_bytes()
        db = self.root / 'conversation.sqlite'
        connection = {'assistant_id': 'delivery-test'}
        store = ProductStore(db, connection)
        try:
            identifier = store.append_assistant('delivery', '结果在这里', 1, attachments=self.collect('附件：`result.zip`'))
        finally:
            store.db.close()
        archive.unlink()
        store = ProductStore(db, connection)
        try:
            [message] = store.page()['data']
            self.assertEqual(message['id'], identifier)
            [item] = message['attachments']
            self.assertEqual(base64.b64decode(item['data'], validate=True), expected)
        finally:
            store.db.close()

    def test_binary_size_and_attachment_count_are_bounded(self):
        self.file('large.zip', b'1234')
        self.file('empty.wav', b'')
        for i in range(5):
            self.file(f'{i}.zip', b'123')
        names = ['large.zip', 'empty.wav', *(f'{i}.zip' for i in range(5))]
        errors = []
        items = self.collect('\n'.join(f'附件：`{name}`' for name in names), max_binary_bytes=3, delivery_errors=errors)
        self.assertEqual([item['name'] for item in items], ['0.zip', '1.zip', '2.zip', '3.zip'])
        self.assertEqual(len(errors), 3)
        self.assertTrue(all('未发送' in error for error in errors))

    def test_production_binary_limit_and_message_budget(self):
        limit = 4 * 1024 * 1024
        self.file('large.zip', b'a' * (limit + 1))
        self.file('first.zip', b'b' * limit)
        self.file('second.zip', b'c' * limit)
        errors = []
        items = self.collect('附件：`large.zip`\n附件：`first.zip`\n附件：`second.zip`', delivery_errors=errors)
        self.assertEqual([(item['name'], item['byte_count']) for item in items], [('first.zip', limit)])
        self.assertTrue(any('4 MiB' in error for error in errors))
        self.assertTrue(any('拆开发送' in error for error in errors))

    def test_images_above_one_mib_deliver_inline_up_to_four_mib(self):
        dream_png = b'\x89PNG\r\n\x1a\n' + (b'p' * (1_800_000 - 8))
        four_mib_png = b'\x89PNG\r\n\x1a\n' + (b'q' * (4 * 1024 * 1024 - 8))
        self.file('dream.png', dream_png)
        self.file('max-inline.png', four_mib_png)
        errors = []
        [dream_item] = self.collect('附件：`dream.png`', delivery_errors=errors)
        self.assertEqual(errors, [])
        self.assertEqual(dream_item['kind'], 'image')
        self.assertEqual(dream_item['media_type'], 'image/png')
        self.assertEqual(dream_item['byte_count'], len(dream_png))
        self.assertEqual(base64.b64decode(dream_item['data'], validate=True), dream_png)
        [four_item] = self.collect('附件：`max-inline.png`', delivery_errors=errors)
        self.assertEqual(errors, [])
        self.assertEqual(four_item['byte_count'], len(four_mib_png))
        self.assertEqual(base64.b64decode(four_item['data'], validate=True), four_mib_png)

    def test_asset_directory_offloads_large_files_and_multi_file_overflow_up_to_50_mib(self):
        assets = self.root / 'assets'
        large_png = b'\x89PNG\r\n\x1a\n' + (b'x' * (5 * 1024 * 1024))
        max_zip = b'z' * (50 * 1024 * 1024)
        too_big = b'o' * (50 * 1024 * 1024 + 1)
        large_html = ('<!doctype html><html><body>' + ('a' * 600_000) + '</body></html>').encode('utf-8')
        self.file('poster.png', large_png)
        self.file('bundle.zip', max_zip)
        self.file('huge.mp4', too_big)
        self.file('report.html', large_html)
        errors = []
        items = self.collect(
            '附件：`poster.png`\n附件：`bundle.zip`\n附件：`huge.mp4`\n附件：`report.html`',
            asset_directory=assets,
            delivery_errors=errors,
        )
        self.assertEqual([item['name'] for item in items], ['poster.png', 'bundle.zip', 'report.html'])
        self.assertEqual(len(errors), 1)
        self.assertIn('50 MiB', errors[0])
        self.assertIn('huge.mp4', errors[0])
        for item, expected in zip(items, (large_png, max_zip, large_html)):
            self.assertNotIn('data', item)
            self.assertNotIn('text', item)
            digest = item['asset_sha256']
            self.assertEqual(len(digest), 64)
            self.assertEqual((assets / digest).read_bytes(), expected)

        # Two 40 MiB files + one 30 MiB file in one message: first two succeed (80 MiB), third hits 100 MiB total limit.
        forty_a = b'A' * (40 * 1024 * 1024)
        forty_b = b'B' * (40 * 1024 * 1024)
        thirty_c = b'C' * (30 * 1024 * 1024)
        self.file('part-a.zip', forty_a)
        self.file('part-b.zip', forty_b)
        self.file('part-c.zip', thirty_c)
        total_errors = []
        total_items = self.collect(
            '附件：`part-a.zip`\n附件：`part-b.zip`\n附件：`part-c.zip`',
            asset_directory=assets,
            delivery_errors=total_errors,
        )
        self.assertEqual([item['name'] for item in total_items], ['part-a.zip', 'part-b.zip'])
        self.assertEqual(len(total_errors), 1)
        self.assertIn('100 MiB', total_errors[0])
        self.assertIn('part-c.zip', total_errors[0])

        # Two 3.5 MiB images in one message: first fits inline, second spills to asset_sha256 cleanly.
        part_a = b'\x89PNG\r\n\x1a\n' + (b'1' * (3_500_000 - 8))
        part_b = b'\x89PNG\r\n\x1a\n' + (b'2' * (3_500_000 - 8))
        self.file('a.png', part_a)
        self.file('b.png', part_b)
        pair_errors = []
        pair = self.collect('附件：`a.png`\n附件：`b.png`', asset_directory=assets, delivery_errors=pair_errors)
        self.assertEqual(pair_errors, [])
        self.assertEqual([item['name'] for item in pair], ['a.png', 'b.png'])
        self.assertIn('data', pair[0])
        self.assertNotIn('data', pair[1])
        self.assertEqual((assets / pair[1]['asset_sha256']).read_bytes(), part_b)

    def test_history_pages_respect_wire_budget_in_both_directions(self):
        payload = b'a' * (4 * 1024 * 1024)
        self.file('report.zip', payload)
        items = self.collect('附件：`report.zip`')
        store = ProductStore(self.root / 'conversation.sqlite', {'assistant_id': 'delivery-test'})
        self.addCleanup(store.db.close)
        for n in range(3):
            store.append_assistant(str(n), '已完成', n, attachments=items)
        for backwards in (False, True):
            seqs = []
            cursor = 4 if backwards else 0
            for index in range(3):
                page = store.page(**({'before': cursor} if backwards else {'after': cursor}))
                [message] = page['data']
                seqs.append(message['seq'])
                self.assertLess(len(json.dumps(page)), 6 * 1024 * 1024)
                self.assertEqual(base64.b64decode(message['attachments'][0]['data']), payload)
                self.assertEqual(page['has_more'], index < 2)
                cursor = page['next_cursor']
            self.assertEqual(seqs, [3, 2, 1] if backwards else [1, 2, 3])


if __name__ == '__main__':
    unittest.main()
