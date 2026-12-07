"""Find new images and write gallery lines for them.

Run in the site folder (c:\\ruuth.net) before deploying.

An image is new if images/<name> is newer than the previous run and <name> is not yet used in any
.html or .js file. For each new image a line is written into imghtml.txt, ready to be copied into a
gallery list in the right .html file (see gallery.js):

    DSC01234.jpg

Add a caption after the name if needed. Missing small images (images/small/small_<name>) are
created from the big image, SMALL_HEIGHT pixels high, so only the big image needs to be exported
from Lightroom. An existing small image is never overwritten. Files are uploaded with the deploy
tool, not by this script.

The time of the previous run is kept in findnewimages.stamp. Without it, the time of imgftp.scr
from the old FTP upload is used, or else all images are checked.

    python findnewimages.py --small

only creates the missing small images of images that pages show as thumbnails, for example after
updatefiles.bat has copied new .html files. An image referred to with a full path (images/<name>)
is shown as is and needs no small image. imghtml.txt and findnewimages.stamp are not changed.
"""
import datetime
import glob
import os
import re
import sys

try:
    from PIL import Image, ImageFilter, ImageOps
except ImportError:
    Image = None

STAMP = 'findnewimages.stamp'
OUTPUT = 'imghtml.txt'
IMAGE_PATTERNS = ['images/*.jpg', 'images/*.png']
SMALL_HEIGHT = 200
SMALL_QUALITY = 80


def last_run_time():
    for name in (STAMP, 'imgftp.scr'):
        if os.path.exists(name):
            return os.path.getmtime(name), name
    return 0, None


def used_names():
    """All text of .html and .js files, for checking whether an image is already used."""
    text = []
    for name in glob.glob('*.html') + glob.glob('*.js'):
        with open(name, encoding='utf-8', errors='replace') as f:
            text.append(f.read())
    return '\n'.join(text)


def is_used(name, text):
    # Whole file name, not part of a longer one such as small_<name> or X<name>
    return re.search(r'(?<![\w.-])(?:images/)?' + re.escape(name) + r'(?![\w.-])', text) is not None


def needs_small(name, text):
    # Bare name as in gallery lists, not images/<name>, or small_<name> used directly
    bare = r'(?<![\w./-])' + re.escape(name) + r'(?![\w.-])'
    return re.search(bare, text) is not None or ('small_' + name) in text


def make_small(path, small):
    """Create small image, SMALL_HEIGHT pixels high, keeping the aspect ratio and color profile."""
    with Image.open(path) as im:
        icc = im.info.get('icc_profile')
        im = ImageOps.exif_transpose(im)
        if im.height > SMALL_HEIGHT:
            width = max(1, round(im.width * SMALL_HEIGHT / im.height))
            im = im.resize((width, SMALL_HEIGHT), Image.LANCZOS)
            im = im.filter(ImageFilter.UnsharpMask(radius=0.6, percent=60, threshold=2))
        options = {}
        if icc:
            options['icc_profile'] = icc
        if not small.lower().endswith('.png'):
            if im.mode not in ('RGB', 'L'):
                im = im.convert('RGB')
            options.update(quality=SMALL_QUALITY, optimize=True)
        im.save(small, **options)
        return im.size


def small_note(name):
    """Create the small image of name if it is missing, return a note about it for printing."""
    small = os.path.join('images', 'small', 'small_' + name)
    small_name = small.replace('\\', '/')
    if os.path.exists(small):
        return ''
    if Image is None:
        return '   MISSING ' + small_name + ' (install Pillow to create it: pip install pillow)'
    try:
        size = make_small(os.path.join('images', name), small)
        return '   created ' + small_name + ' ' + str(size[0]) + 'x' + str(size[1])
    except Exception as e:
        return '   MISSING ' + small_name + ', creating failed: ' + str(e)


def image_files():
    return sorted(set(f for p in IMAGE_PATTERNS for f in glob.glob(p)), key=os.path.getmtime)


def create_missing_smalls():
    print('python findnewimages.py --small')
    print('- creates missing small images of images used in .html and .js files')
    text = used_names()
    count = 0
    for path in image_files():
        name = os.path.basename(path)
        if not os.path.exists(os.path.join('images', 'small', 'small_' + name)) and needs_small(name, text):
            print(name + small_note(name))
            count += 1
    print(str(count) + ' missing small images')


def main():
    if '--small' in sys.argv[1:]:
        create_missing_smalls()
        return

    print('python findnewimages.py')
    print('- finds new images that are not in any .html or .js file')
    print('- writes gallery lines for them into ' + OUTPUT)
    print('')

    since, since_file = last_run_time()
    if since_file:
        when = datetime.datetime.fromtimestamp(since).strftime('%Y-%m-%d %H:%M')
        print('Images changed after ' + when + ' (' + since_file + ')')
    else:
        print('No previous run found, checking all images')

    text = used_names()
    files = image_files()
    new_images = []
    for path in files:
        name = os.path.basename(path)
        if os.path.getmtime(path) > since and not is_used(name, text):
            new_images.append(name)

    with open(OUTPUT, 'w', encoding='utf-8') as f:
        for name in new_images:
            f.write(name + '\n')

    print('')
    for name in new_images:
        print('New image ' + name + small_note(name))
    print('')
    print(str(len(new_images)) + ' new images written into ' + OUTPUT)
    print('- copy the lines into the gallery lists of the right .html files')

    # Remember this run
    with open(STAMP, 'w') as f:
        f.write(datetime.datetime.now().isoformat() + '\n')


main()
