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

import io

from PIL import Image, ImageCms, ImageFilter, ImageOps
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


def read_taken(exif):
    """When the photo was taken, as 'YYYY-MM-DD HH:MM:SS', or None."""
    sub = exif.get_ifd(EXIF_IFD)
    for raw in (sub.get(DATETIME_ORIGINAL), sub.get(DATETIME_DIGITIZED), exif.get(DATETIME)):
        if not raw:
            continue
        try:
            return datetime.strptime(str(raw).strip()[:19], '%Y:%m:%d %H:%M:%S').strftime('%Y-%m-%d %H:%M:%S')
        except ValueError:
            continue
    return None


SRGB = ImageCms.createProfile('sRGB')


def to_srgb(im):
    """iPhone photos use a wider colour space (Display P3). Convert to standard
    sRGB so colours stay right after the metadata is removed."""
    icc = im.info.get('icc_profile')
    if im.mode not in ('RGB', 'RGBA'):
        im = im.convert('RGBA' if 'A' in im.getbands() else 'RGB')
    if not icc:
        return im
    try:
        src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
        return ImageCms.profileToProfile(im, src, SRGB, outputMode=im.mode)
    except Exception:
        return im


def fingerprint(im):
    """256-bit picture fingerprint (difference hash). The same photo gives the
    same or almost the same fingerprint, even after converting or shrinking."""
    small = im.convert('L').resize((17, 16), Image.BILINEAR)
    px = small.tobytes()
    bits = 0
    for row in range(16):
        for col in range(16):
            bits = (bits << 1) | (1 if px[row * 17 + col] > px[row * 17 + col + 1] else 0)
    return '%064x' % bits


def distance(a, b):
    return bin(int(a, 16) ^ int(b, 16)).count('1')


def is_duplicate(fp, taken, known):
    """True if a photo already in the frame looks the same and was taken at the
    same moment (or one of them has no time). Burst shots taken a second apart
    are kept."""
    for other_fp, other_taken in known:
        if distance(fp, other_fp) <= 6 and (not taken or not other_taken or taken == other_taken):
            return True
    return False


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


# Neighbourhoods of big cities show as the city itself
CITY_PARTS = {'Christianshavn': 'Koppenhága', 'Copenhagen': 'Koppenhága',
              'Frederiksberg': 'Koppenhága', 'Opéra': 'Párizs'}


def big_city(town, hit):
    if hit.get('state') == 'Budapest':
        return 'Budapest'
    if hit.get('state') in ('Vienna', 'Wien') or hit.get('state') == 'State of Vienna':
        return 'Bécs'
    if hit.get('country_code') == 'FR':
        if hit.get('county') == 'Paris' or town.startswith('Paris '):
            return 'Párizs'
        if town.startswith('Marseille '):
            return 'Marseille'
    return CITY_PARTS.get(town, town)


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
        town = big_city(town, hit)
        cc = hit.get('country_code', '')
        country = countries.get(cc, hit.get('country', cc))
        names.append(', '.join(x for x in (town, country) if x))
    return names


def make_background(name):
    """Tiny, blurred, darkened copy used behind portrait photos on a landscape screen."""
    out = os.path.join(BG_DIR, name if name.lower().endswith('.jpg') else name + '.jpg')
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
    # compare without upper/lower case: IMG_1.HEIC must not become IMG_1.jpg
    # next to a different photo called IMG_1.JPG
    folder = os.path.dirname(base)
    taken = {f.lower() for f in os.listdir(folder or '.')}
    out = base + '.jpg'
    n = 1
    while os.path.basename(out).lower() in taken:
        out = '%s_%d.jpg' % (base, n)
        n += 1
    return out


def read_photo(path):
    """Open a photo upright and in sRGB; return (image, taken, gps, fingerprint)."""
    with Image.open(path) as src:
        exif = src.getexif()
        taken = read_taken(exif)
        gps = read_gps(exif)
        icc = src.info.get('icc_profile')
        im = ImageOps.exif_transpose(src)
        im.load()
    if icc:
        im.info['icc_profile'] = icc
    im = to_srgb(im)
    return im, taken, gps, fingerprint(im)


def save_photo(im, path):
    """Shrink, convert HEIC to JPG, save without metadata. Returns the file name."""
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
    return os.path.basename(out)


def give_back(name):
    """A file from the Drive folder could not be used: do not publish the
    original, and do not count it as done, so that it stays in Drive."""
    try:
        with open('.drive_new.json', encoding='utf-8') as fh:
            mark = json.load(fh).get(name)
        if not mark:
            return
        with open('drive_seen.json', encoding='utf-8') as fh:
            seen = json.load(fh)
        with open('drive_seen.json', 'w', encoding='utf-8') as fh:
            json.dump([m for m in seen if m != mark], fh, indent=0)
        os.remove(os.path.join(PHOTO_DIR, name))
        print('Left in Drive: %s' % name)
    except (OSError, ValueError):
        pass


def main():
    entries = load_list()
    present = set(os.listdir(PHOTO_DIR))
    # A photo re-uploaded under exactly the same name replaces the prepared
    # copy on GitHub: its size changes, so prepare it again.
    for fname in list(entries):
        size = entries[fname].get('size')
        if fname in present and size and os.path.getsize(os.path.join(PHOTO_DIR, fname)) != size:
            del entries[fname]
    # shortest names first, so "IMG_1.jpg" is kept and "IMG_1 copy.jpg" is the duplicate
    todo = sorted((f for f in present
                   if f.lower().endswith(READY_EXT + HEIC_EXT) and f not in entries
                   and not f.startswith('.')),
                  key=lambda f: (len(os.path.splitext(f)[0]), f))
    # fingerprints of the photos already in the frame
    known = []
    for fname, entry in entries.items():
        if fname not in present:
            continue
        if not entry.get('fp'):
            try:
                with Image.open(os.path.join(PHOTO_DIR, fname)) as old:
                    entry['fp'] = fingerprint(to_srgb(ImageOps.exif_transpose(old)))
            except Exception:
                continue
        known.append((entry['fp'], entry.get('taken')))
        if not entry.get('size'):
            entry['size'] = os.path.getsize(os.path.join(PHOTO_DIR, fname))

    new = []
    removed = 0
    for name in todo:
        path = os.path.join(PHOTO_DIR, name)
        try:
            im, taken, gps, fp = read_photo(path)
        except Exception as err:            # one bad file must not stop the rest
            print('Skipped %s: %s' % (name, err))
            give_back(name)
            continue
        if is_duplicate(fp, taken, known):
            im.close()
            os.remove(path)
            removed += 1
            print('Removed duplicate: %s' % name)
            continue
        try:
            out = save_photo(im, path)
        except Exception as err:
            print('Skipped %s: %s' % (name, err))
            give_back(name)
            continue
        known.append((fp, taken))
        print('Prepared %s -> %s (taken %s, gps %s)' % (name, out, taken, 'yes' if gps else 'no'))
        new.append({'file': out, 'taken': taken, 'gps': gps, 'fp': fp})

    with_gps = [n for n in new if n['gps']]
    for item, place in zip(with_gps, place_names([n['gps'] for n in with_gps])):
        item['place'] = place
    for item in new:
        entry = {'file': item['file'], 'fp': item['fp'],
                 'size': os.path.getsize(os.path.join(PHOTO_DIR, item['file']))}
        if item['taken']:
            entry['taken'] = item['taken']
            entry['date'] = item['taken'][:10]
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
    print('%d photos in the list, %d duplicates removed' % (len(final), removed))


if __name__ == '__main__':
    main()
