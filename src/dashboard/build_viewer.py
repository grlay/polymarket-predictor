"""Build the offline replay viewer: one self-contained HTML page from data/retro/out/viewer.json.

    python -m src.dashboard.build_viewer [viewer.json] [--output artifacts/replay_viewer.html]

No server, no network, no model calls: the data is embedded in the page. Open the file in any browser.
"""
import argparse
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[2]
TEMPLATE = pathlib.Path(__file__).with_name('replay_viewer.html')


def build(data_path, output):
    data = json.loads(pathlib.Path(data_path).read_text(encoding='utf-8'))
    blob = json.dumps(data, ensure_ascii=False).replace('</', '<\\/')      # cannot close the <script> early
    page = TEMPLATE.read_text(encoding='utf-8').replace('/*__DATA__*/null', blob, 1)
    output = pathlib.Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding='utf-8')
    return output


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('data', nargs='?', default=str(ROOT / 'data' / 'retro' / 'out' / 'viewer.json'))
    ap.add_argument('--output', default=str(ROOT / 'artifacts' / 'replay_viewer.html'))
    a = ap.parse_args()
    out = build(a.data, a.output)
    print(f'wrote {out} ({out.stat().st_size / 1e6:.1f} MB): open it in a browser; works offline')
