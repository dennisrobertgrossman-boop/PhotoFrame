"""Bring new photos from the shared Google Drive folder into photos/.

Runs every night on GitHub, before process_photos.py. The folder's address is
kept in the repository secret DRIVE_FOLDER, because this repository is public
and the originals in Drive still hold their exact GPS position. For the same
reason nothing here prints a Drive ID or link: the run logs are public too.

drive_seen.json remembers what was already fetched (as fingerprints, not IDs),
so a photo you delete from the frame does not come back the next night. The
clean-up script in Google Drive reads the same list: it only removes photos from
the Drive folder that are listed there, so that really are on the frame.
"""
import hashlib
import html
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

PHOTO_DIR = 'photos'
SEEN_FILE = 'drive_seen.json'
NEW_FILE = '.drive_new.json'        # file name -> mark, for process_photos.py only
READY_EXT = ('.jpg', '.jpeg', '.png', '.heic', '.heif')
MAX_PER_RUN = 400
MAX_FILE = 60 * 1024 * 1024
SITE_LIMIT = 900 * 1024 * 1024      # GitHub Pages allows about 1 GB

opener = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
opener.addheaders = [('User-Agent', 'Mozilla/5.0 (photo frame)')]


def get(url, limit=MAX_FILE):
    """Download with three tries. Errors never mention the address."""
    problem = ''
    for attempt in range(3):
        if attempt:
            time.sleep(5 * attempt)
        try:
            with opener.open(url, timeout=120) as r:
                data = r.read(limit + 1)
                if len(data) > limit:
                    raise RuntimeError('file is too large')
                return data
        except urllib.error.HTTPError as err:
            problem = 'HTTP %d' % err.code
            if err.code in (401, 403, 404):
                break
        except RuntimeError:
            raise
        except Exception as err:
            problem = type(err).__name__
    raise RuntimeError(problem)


def folder_id(value):
    match = re.search(r'folders/([\w-]{10,})', value) or re.search(r'[?&]id=([\w-]{10,})', value)
    if match:
        return match.group(1)
    value = value.strip()
    return value if re.fullmatch(r'[\w-]{10,}', value) else None


def list_folder(fid, depth=0):
    """[(file id, name)] in the folder and its subfolders."""
    page = get('https://drive.google.com/embeddedfolderview?id=%s' % fid).decode('utf-8', 'replace')
    if 'flip-entries' not in page:
        raise RuntimeError('the folder page looks different than expected')
    found = []
    for part in page.split('class="flip-entry"')[1:]:
        link = re.search(r'href="([^"]+)"', part)
        title = re.search(r'class="flip-entry-title">(.*?)</div>', part, re.S)
        if not link or not title:
            continue
        url, name = html.unescape(link.group(1)), html.unescape(title.group(1)).strip()
        sub = re.search(r'/folders/([\w-]+)', url)
        one = re.search(r'/file/d/([\w-]+)', url)
        if sub and depth < 3:
            found += list_folder(sub.group(1), depth + 1)
        elif one:
            found.append((one.group(1), name))
    return found


def looks_like_photo(data):
    return (data[:3] == b'\xff\xd8\xff' or data[:8] == b'\x89PNG\r\n\x1a\n'
            or data[4:8] == b'ftyp')


def site_size():
    total = 0
    for folder in (PHOTO_DIR, 'backgrounds'):
        if os.path.isdir(folder):
            total += sum(os.path.getsize(os.path.join(folder, f)) for f in os.listdir(folder))
    return total


def main():
    secret = os.environ.get('DRIVE_FOLDER', '').strip()
    if not secret:
        print('DRIVE_FOLDER is not set, so the Drive folder is skipped.')
        return 0
    fid = folder_id(secret)
    if not fid:
        print('DRIVE_FOLDER is not a Google Drive folder link.')
        return 1
    try:
        files = list_folder(fid)
    except RuntimeError as err:
        print('Could not open the Drive folder (%s). It must be shared as '
              '"Anyone with the link: Viewer".' % err)
        return 1

    try:
        with open(SEEN_FILE, encoding='utf-8') as fh:
            seen = set(json.load(fh))
    except (OSError, ValueError):
        seen = set()

    new = {}
    size = site_size()
    added = skipped = failed = 0
    os.makedirs(PHOTO_DIR, exist_ok=True)
    for file_id, name in files:
        # salted with the secret, so the ID cannot be worked out from the list
        mark = hashlib.sha256((fid + '/' + file_id).encode()).hexdigest()[:24]
        if mark in seen:
            continue
        stem, ext = os.path.splitext(name)
        if ext.lower() not in READY_EXT:
            skipped += 1                       # videos and other files
            continue
        if added >= MAX_PER_RUN:
            print('Enough for one night, the rest comes next time.')
            break
        if size > SITE_LIMIT:
            print('The frame is almost full (about 1 GB). No more photos were added.')
            break
        try:
            data = get('https://drive.usercontent.google.com/download?id=%s'
                       '&export=download&confirm=t' % urllib.parse.quote(file_id))
            if not looks_like_photo(data):
                raise RuntimeError('not a photo')
        except RuntimeError as err:
            failed += 1                        # not marked as seen: tried again next time
            print('Could not fetch one file: %s' % err)
            if failed >= 15 and not added:
                break
            continue
        # The extra letters keep it from replacing another photo of the same name
        stem = re.sub(r'[^\w.-]+', '_', stem).strip('._')[:60] or 'photo'
        out = '%s_%s%s' % (stem, mark[:6], ext)
        with open(os.path.join(PHOTO_DIR, out), 'wb') as fh:
            fh.write(data)
        new[out] = mark
        seen.add(mark)
        size += 700 * 1024                     # typical size after shrinking
        added += 1
        time.sleep(0.3)

    with open(SEEN_FILE, 'w', encoding='utf-8') as fh:
        json.dump(sorted(seen), fh, indent=0)
    with open(NEW_FILE, 'w', encoding='utf-8') as fh:
        json.dump(new, fh)
    print('Drive folder: %d files, %d new photos, %d not photos, %d failed'
          % (len(files), added, skipped, failed))
    return 0


if __name__ == '__main__':
    sys.exit(main())
