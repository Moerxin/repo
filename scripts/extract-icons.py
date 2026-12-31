#!/usr/bin/env python3
# 从 debs/*.deb 里提取插件实际图标，写到 sileodepiction/<slug>/icon.png
# 只读 deb 内的 PNG 资源，不执行包内任何代码；单包失败不影响其他包。
import io, json, os, plistlib, re, struct, subprocess, sys, tarfile, zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(ROOT)

def slug(pkg):
    return re.sub(r'[^a-z0-9]+', '-', pkg.lower()).strip('-')

def ar_members(path):
    data = open(path, 'rb').read()
    if data[:8] != b'!<arch>\n':
        raise ValueError('not a deb (ar)')
    out, off = {}, 8
    while off + 60 <= len(data):
        hdr = data[off:off+60]
        name = hdr[0:16].decode('utf-8', 'replace').strip().rstrip('/')
        try:
            size = int(hdr[48:58].decode().strip() or 0)
        except Exception:
            break
        out[name] = data[off+60:off+60+size]
        off += 60 + size + (size & 1)
    return out

def open_tar(raw, name):
    if name.endswith('.zst'):
        p = subprocess.run(['unzstd', '-c'], input=raw, capture_output=True)
        if p.returncode != 0:
            raise ValueError('unzstd failed')
        raw = p.stdout
    return tarfile.open(fileobj=io.BytesIO(raw), mode='r:*')

def read_control(members):
    for name, raw in members.items():
        if name.startswith('control.tar'):
            tf = open_tar(raw, name)
            for m in tf.getmembers():
                if os.path.basename(m.name) == 'control' and m.isfile():
                    txt = tf.extractfile(m).read().decode('utf-8', 'replace')
                    d = {}
                    for line in txt.splitlines():
                        if ':' in line and not line.startswith(' '):
                            k, v = line.split(':', 1)
                            d[k.strip().lower()] = v.strip()
                    return d
    return {}

def png_size(raw):
    if len(raw) < 24 or raw[:8] != b'\x89PNG\r\n\x1a\n':
        return None
    # IHDR 可能是 CgBI 之后，逐块找
    off = 8
    while off + 8 <= len(raw):
        ln = struct.unpack('>I', raw[off:off+4])[0]
        typ = raw[off+4:off+8]
        if typ == b'IHDR' and off + 16 <= len(raw):
            w, h = struct.unpack('>II', raw[off+8:off+16])
            return w, h
        off += 12 + ln
    return None


def convert_cgbi(raw):
    """iPhone 优化 PNG (CgBI) 转标准 PNG，否则非 iOS 端/Sileo 可能显示空白。失败返回原图。"""
    try:
        if raw[:8] != b'\x89PNG\r\n\x1a\n':
            return raw
        off, ihdr, idat, cgbi = 8, None, b'', False
        while off + 8 <= len(raw):
            ln = struct.unpack('>I', raw[off:off+4])[0]
            typ = raw[off+4:off+8]
            data = raw[off+8:off+8+ln]
            if typ == b'CgBI':
                cgbi = True
            elif typ == b'IHDR':
                ihdr = data
            elif typ == b'IDAT':
                idat += data
            off += 12 + ln
        if not cgbi or not ihdr:
            return raw
        w, h, depth, ctype = struct.unpack('>IIBB', ihdr[:10])
        if depth != 8 or ctype not in (2, 6):
            return raw
        bpp = 4 if ctype == 6 else 3
        dec = zlib.decompressobj(-15).decompress(idat)
        stride = w * bpp
        if len(dec) < (stride + 1) * h:
            return raw
        out_rows, prev = [], bytearray(stride)
        pos = 0
        for _y in range(h):
            filt = dec[pos]; pos += 1
            row = bytearray(dec[pos:pos+stride]); pos += stride
            for i in range(stride):
                a = row[i-bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i-bpp] if i >= bpp else 0
                if filt == 1:
                    row[i] = (row[i] + a) & 0xff
                elif filt == 2:
                    row[i] = (row[i] + b) & 0xff
                elif filt == 3:
                    row[i] = (row[i] + (a + b) // 2) & 0xff
                elif filt == 4:
                    pp = a + b - c
                    pa, pb, pc = abs(pp-a), abs(pp-b), abs(pp-c)
                    pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                    row[i] = (row[i] + pr) & 0xff
            # BGRA -> RGBA，去预乘
            for i in range(0, stride, bpp):
                row[i], row[i+2] = row[i+2], row[i]
                if bpp == 4:
                    al = row[i+3]
                    if 0 < al < 255:
                        for j in range(3):
                            row[i+j] = min(255, row[i+j] * 255 // al)
            out_rows.append(b'\x00' + bytes(row))
            prev = row
        def chunk(typ, data):
            c = struct.pack('>I', len(data)) + typ + data
            return c + struct.pack('>I', zlib.crc32(typ + data) & 0xffffffff)
        return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr)
                + chunk(b'IDAT', zlib.compress(b''.join(out_rows)))
                + chunk(b'IEND', b''))
    except Exception:
        return raw

EXCLUDE = ('banner', 'screenshot', 'preview', 'background', 'wallpaper',
           'header', 'launchimage', 'splash', 'chevron', 'arrow',
           'checkmark', 'separator', 'shadow', 'mask', 'placeholder')

def score(path, size, wh, hinted):
    p = path.lower()
    base = os.path.basename(p)
    if any(x in base for x in EXCLUDE):
        return -1
    if wh is None:
        # 有些插件的 icon@3x.png 实际是 JPEG/WebP 数据，Sileo 能直接显示；
        # 设置包里明确叫 icon 的就信任它
        if 'preferencebundles/' in p and base.startswith('icon'):
            wh = (87, 87)
        else:
            return -1
    w, h = wh
    if not (40 <= w <= 1024 and 40 <= h <= 1024):
        return -1
    if not (0.7 <= w / float(h) <= 1.43):
        return -1
    s = 0
    if base in hinted:
        s += 100
    if 'preferencebundles/' in p:
        s += 40
    if 'preferenceloader/' in p:
        s += 25
    if 'controlcenter/' in p or 'ccsupport' in p:
        s += 35
    if '/applications/' in p or p.startswith('applications/'):
        s += 35
    if 'application support/' in p and 'button' in base and w >= 256:
        s += 40  # 如 YouTubeReborn 的大图 logo 按钮
    if base.startswith('settingsicon'):
        s += 65
    elif 'appicon' in base:
        s += 45
    elif base.startswith('icon'):
        s += 45
    elif 'icon' in base:
        s += 30
    elif 'logo' in base:
        s += 15
    elif 'application support/' in p and 'button' in base and w >= 256:
        s += 5
    else:
        # 设置包里无 icon 字样的方形图也可能是插件图标，但优先级低
        if 'preferencebundles/' not in p:
            return -1
        s += 5
    if '@3x' in base:
        s += 12
    elif '@2x' in base:
        s += 8
    # 尺寸接近 180-270 最适合 Sileo 列表
    s += max(0, 20 - abs(w - 216) // 24)
    if size < 800:
        s -= 10
    return s

def hinted_icons(tf, members):
    hints = set()
    for m in members:
        p = m.name.lower()
        if not m.isfile() or not p.endswith('.plist'):
            continue
        if 'preferenceloader/' not in p and os.path.basename(p) != 'info.plist':
            continue
        try:
            d = plistlib.loads(tf.extractfile(m).read())
        except Exception:
            continue
        def walk(x):
            if isinstance(x, dict):
                for k, v in x.items():
                    if k.lower() in ('icon', 'cfbundleiconfiles', 'cfbundleiconfile') :
                        if isinstance(v, str):
                            hints.add(os.path.basename(v).lower())
                            hints.add(os.path.basename(v).lower() + '.png')
                        elif isinstance(v, list):
                            for i in v:
                                if isinstance(i, str):
                                    hints.add(os.path.basename(i).lower() + '.png')
                    walk(v)
            elif isinstance(x, list):
                for i in x:
                    walk(i)
        walk(d)
    # @2x/@3x 变体
    extra = set()
    for hname in hints:
        stem = hname[:-4] if hname.endswith('.png') else hname
        extra.update([stem + '.png', stem + '@2x.png', stem + '@3x.png'])
    return hints | extra

def extract_one(path):
    members = ar_members(path)
    ctl = read_control(members)
    pkg = ctl.get('package')
    if not pkg:
        return None
    for name, raw in members.items():
        if not name.startswith('data.tar'):
            continue
        tf = open_tar(raw, name)
        ms = tf.getmembers()
        hints = hinted_icons(tf, ms)
        best = None
        cands = []
        for m in ms:
            if not m.isfile() or not m.name.lower().endswith('.png'):
                continue
            if not (100 <= m.size <= 3000000):
                continue
            data = tf.extractfile(m).read()
            wh = png_size(data)
            sc = score(m.name, m.size, wh, hints)
            if wh is None and sc >= 0: wh = (87, 87)
            cands.append({'path': m.name, 'size': m.size, 'wh': wh, 'score': sc})
            if sc >= 0 and (best is None or sc > best[0]):
                best = (sc, m.name, data, wh)
        cands.sort(key=lambda x: -x['score'])
        return pkg, ctl.get('version', ''), best, cands[:12]
    return pkg, ctl.get('version', ''), None, []

def newer(a, b):
    try:
        return subprocess.run(['dpkg', '--compare-versions', a, 'gt', b]).returncode == 0
    except Exception:
        return a > b

def main():
    manifest = {}
    try:
        manifest = json.load(open('icons.json', encoding='utf-8'))
    except Exception:
        pass
    chosen = {}
    for fn in sorted(os.listdir('debs')):
        if not fn.endswith('.deb'):
            continue
        try:
            r = extract_one(os.path.join('debs', fn))
        except Exception as e:
            print('icon skip', fn, e)
            continue
        if not r:
            continue
        pkg, ver, best, cands = r
        if pkg in chosen and not newer(ver, chosen[pkg][0]):
            continue
        chosen[pkg] = (ver, fn, best, cands)
    manifest['_candidates'] = {pkg: c for pkg, (ver, fn, best, c) in chosen.items() if not best}
    for pkg, (ver, fn, best, cands) in sorted(chosen.items()):
        if not best:
            print('icon none', pkg)
            continue
        sc, src, data, wh = best
        d = os.path.join('sileodepiction', slug(pkg))
        os.makedirs(d, exist_ok=True)
        data = convert_cgbi(data)
        with open(os.path.join(d, 'icon.png'), 'wb') as f:
            f.write(data)
        manifest[pkg] = {'version': ver, 'deb': fn, 'source': src,
                         'width': wh[0], 'height': wh[1], 'size': len(data),
                         'url': 'https://moerxin.github.io/repo/sileodepiction/%s/icon.png' % slug(pkg)}
        print('icon ok', pkg, src, wh)
    with open('icons.json', 'w', encoding='utf-8') as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2, sort_keys=True)
    print('icons extracted:', sum(1 for v in chosen.values() if v[2]), '/', len(chosen))

if __name__ == '__main__':
    main()
