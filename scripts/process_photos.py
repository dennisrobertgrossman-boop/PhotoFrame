"""Prepare uploaded photos for the frame. Runs on GitHub after every upload.

For each photo that is not yet in photos.json:
  1. read the date it was taken and its GPS position from the photo's metadata,
  2. turn the GPS position into a town and country name (offline, no web service),
  3. convert iPhone HEIC/HEIF photos to JPG,
  4. rotate it upright, shrink it to max 2000 px and save it WITHOUT metadata,
     so the exact GPS position is not published,
then write photos.json with file name, date and place for every photo.
"""
import json
import os
import re
from datetime import datetime

from PIL import Image, ImageFilter, ImageOps
import pillow_heif

pillow_heif.register_heif_opener()

PHOTO_DIR = 'photos'
LIST_FILE = 'photos.json'
BG_DIR = 'backgrounds'   # small blurred copies that fill the black bars
MAX_SIDE = 2000
READY_EXT = ('.jpg', '.jpeg', '.png')
HEIC_EXT = ('.heic', '.heif')

# EXIF tag numbers
DATETIME_ORIGINAL = 36867
DATETIME_DIGITIZED = 36868
DATETIME = 306
EXIF_IFD = 0x8769
GPS_IFD = 0x8825


def load_list():
    try:
        with open(LIST_FILE, encoding='utf-8') as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    entries = {}
    for item in data:
        if isinstance(item, str):        # old format: just file names
            entries[item] = {'file': item}
        elif isinstance(item, dict) and item.get('file'):
            entries[item['file']] = item
    return entries


def read_date(exif):
    sub = exif.get_ifd(EXIF_IFD)
    for raw in (sub.get(DATETIME_ORIGINAL), sub.get(DATETIME_DIGITIZED), exif.get(DATETIME)):
        if not raw:
            continue
        try:
            return datetime.strptime(str(raw).strip()[:19], '%Y:%m:%d %H:%M:%S').strftime('%Y-%m-%d')
        except ValueError:
            continue
    return None


def to_degrees(value, ref):
    if isinstance(ref, bytes):
        ref = ref.decode('ascii', 'ignore')
    ref = (ref or '').strip().upper()
    d, m, s = (float(x) for x in value)
    deg = d + m / 60 + s / 3600
    return -deg if ref in ('S', 'W') else deg


def read_gps(exif):
    gps = exif.get_ifd(GPS_IFD)
    try:
        lat = to_degrees(gps[2], gps.get(1, 'N'))
        lon = to_degrees(gps[4], gps.get(3, 'E'))
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    if lat == 0 and lon == 0:
        return None
    return lat, lon


def place_names(coords):
    """Town + country (country in Hungarian) for each coordinate, offline."""
    if not coords:
        return []
    import reverse_geocode
    from babel import Locale
    countries = Locale('hu').territories
    names = []
    for hit in reverse_geocode.search(coords):
        town = (hit.get('city') or '').strip()
        # "Budapest VI. kerület" -> "Budapest" (the nearest district is often wrong)
        town = re.sub(r'\s+[IVXLC]+\.\s*kerület$', '', town)
        cc = hit.get('country_code', '')
        country = countries.get(cc, hit.get('country', cc))
        names.append(', '.join(x for x in (town, country) if x))
    return names


def make_background(name):
    """Tiny, blurred, darkened copy used behind portrait photos on a landscape screen."""
    out = os.path.join(BG_DIR, os.path.splitext(name)[0] + '.jpg')
    if os.path.exists(out):
        return out
    with Image.open(os.path.join(PHOTO_DIR, name)) as im:
        im = im.convert('RGB')
        im.thumbnail((200, 200))
        im = im.filter(ImageFilter.GaussianBlur(6))
        im = Image.eval(im, lambda v: int(v * 0.55))
        im.save(out, 'JPEG', quality=70)
    return out


def free_name(base):
    out = base + '.jpg'
    n = 1
    while os.path.exists(out):
        out = '%s_%d.jpg' % (base, n)
        n += 1
    return out


def process(path):
    """Return (new_file_name, date, gps) after converting and shrinking."""
    with Image.open(path) as im:
        exif = im.getexif()
        date = read_date(exif)
        gps = read_gps(exif)
        im = ImageOps.exif_transpose(im)
        im.thumbnail((MAX_SIDE, MAX_SIDE))
        is_heic = path.lower().endswith(HEIC_EXT)
        if is_heic:
            out = free_name(os.path.splitext(path)[0])
        else:
            out = path
        if out.lower().endswith('.png'):
            im.save(out, 'PNG')            # saved without metadata
        else:
            if im.mode not in ('RGB', 'L'):
                im = im.convert('RGB')
            im.save(out, 'JPEG', quality=85)   # saved without metadata
    if is_heic:
        os.remove(path)
    return os.path.basename(out), date, gps


def main():
    entries = load_list()
    present = set(os.listdir(PHOTO_DIR))
    todo = sorted(f for f in present
                  if f.lower().endswith(READY_EXT + HEIC_EXT) and f not in entries
                  and not f.startswith('.'))
    new = []
    for name in todo:
        try:
            out, date, gps = process(os.path.join(PHOTO_DIR, name))
        except Exception as err:            # one bad file must not stop the rest
            print('Skipped %s: %s' % (name, err))
            continue
        print('Prepared %s -> %s (date %s, gps %s)' % (name, out, date, 'yes' if gps else 'no'))
        new.append({'file': out, 'date': date, 'gps': gps})

    with_gps = [n for n in new if n['gps']]
    for item, place in zip(with_gps, place_names([n['gps'] for n in with_gps])):
        item['place'] = place
    for item in new:
        entry = {'file': item['file']}
        if item['date']:
            entry['date'] = item['date']
        if item.get('place'):
            entry['place'] = item['place']
        entries[item['file']] = entry

    present = set(os.listdir(PHOTO_DIR))
    final = [entries[f] for f in sorted(entries) if f in present]

    # blurred backgrounds: make missing ones, remove ones whose photo was deleted
    os.makedirs(BG_DIR, exist_ok=True)
    keep = set()
    for entry in final:
        try:
            bg = make_background(entry['file'])
            entry['bg'] = bg.replace(os.sep, '/')
            keep.add(os.path.basename(bg))
        except Exception as err:
            print('No background for %s: %s' % (entry['file'], err))
    for f in os.listdir(BG_DIR):
        if f not in keep:
            os.remove(os.path.join(BG_DIR, f))
    with open(LIST_FILE, 'w', encoding='utf-8') as fh:
        json.dump(final, fh, ensure_ascii=False, indent=0)
    print('%d photos in the list' % len(final))


if __name__ == '__main__':
    main()
