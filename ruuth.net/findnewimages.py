"""Find new images and write gallery lines for them.

Run in the site folder (c:\\ruuth.net) before deploying.

An image is new if images/<name> is newer than the previous run and <name> is not yet used in any
.html or .js file. For each new image a line is written into imghtml.txt, ready to be copied into a
gallery list in the right .html file (see gallery.js):

    DSC01234.jpg

Add a caption after the name if needed. Missing small images (images/small/small_<name>) are
reported. Files are uploaded with the deploy tool, not by this script.

The time of the previous run is kept in findnewimages.stamp. Without it, the time of imgftp.scr
from the old FTP upload is used, or else all images are checked.
"""
import datetime
import glob
import os
import re

STAMP = 'findnewimages.stamp'
OUTPUT = 'imghtml.txt'
IMAGE_PATTERNS = ['images/*.jpg', 'images/*.png']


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


def main():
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
    files = sorted(set(f for p in IMAGE_PATTERNS for f in glob.glob(p)), key=os.path.getmtime)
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
        small = os.path.join('images', 'small', 'small_' + name)
        note = '' if os.path.exists(small) else '   MISSING ' + small.replace('\\', '/')
        print('New image ' + name + note)
    print('')
    print(str(len(new_images)) + ' new images written into ' + OUTPUT)
    print('- copy the lines into the gallery lists of the right .html files')

    # Remember this run
    with open(STAMP, 'w') as f:
        f.write(datetime.datetime.now().isoformat() + '\n')


main()
