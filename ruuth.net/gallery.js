// Builds image galleries from short text lists and starts GLightbox.
//
// Usage in a page, after the GLightbox script and css:
//
//     <h2>Val Cenis 2025</h2>
//     <div class="flex-container3 gallery" data-gallery="skiing">
//         DSC07271-Edit.jpg  Photo by T.Seesto
//         DSC07340.jpg
//         video  https://youtu.be/1wxDUZAU8uk  first_frame.jpg
//     </div>
//     ...
//     <script src="gallery.js"></script>
//
// One item per line:
//   file [caption]                   Photo images/file with thumbnail images/small/small_file.
//   video url thumbnail [link text]  YouTube video, opens in a new tab. Link text defaults to
//                                    "YouTube video".
// A caption can have several lines separated with " | ", and can contain HTML such as <br>.
// A thumbnail name containing "/" is used as is, e.g. images/SkiingVideo2021.jpg.
// Empty lines and lines starting with # are ignored.
//
// The lightbox title is the section title followed by the caption. The section title is the
// data-title attribute of the gallery, or the text of the <h2> just before the gallery.

(function() {

    // Plain text of an HTML fragment, <br> as a space
    function htmlToText(s) {
        var div = document.createElement('div');
        div.innerHTML = s.replace(/<br\s*\/?>/gi, ' ');
        return div.textContent.replace(/\s+/g, ' ').trim();
    }

    function sectionTitle(gallery) {
        if (gallery.dataset.title) {
            return gallery.dataset.title;
        }
        var el = gallery.previousElementSibling;
        if (el && el.tagName == 'H2') {
            return el.textContent.replace(/\s+/g, ' ').trim();
        }
        return '';
    }

    function thumbnailPath(name) {
        return name.indexOf('/') >= 0 ? name : 'images/small/small_' + name;
    }

    function youtubeLink(url) {
        var a = document.createElement('a');
        a.href = url;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        return a;
    }

    function videoItem(url, thumbnail, text) {
        var div = document.createElement('div');
        var a = youtubeLink(url);
        var img = document.createElement('img');
        img.src = thumbnailPath(thumbnail);
        img.alt = 'Video';
        a.appendChild(img);
        div.appendChild(a);
        div.appendChild(document.createElement('br'));
        a = youtubeLink(url);
        var small = document.createElement('small');
        small.innerHTML = text || 'YouTube video';
        a.appendChild(small);
        div.appendChild(a);
        return div;
    }

    function photoItem(file, caption, galleryName, title) {
        var div = document.createElement('div');
        var lines = caption ? caption.split(/\s+\|\s+/) : [];
        var texts = lines.map(htmlToText);
        var a = document.createElement('a');
        a.href = 'images/' + file;
        a.className = 'glightbox';
        a.setAttribute('data-gallery', galleryName);
        var fullTitle = [title].concat(texts).filter(Boolean).join(', ');
        if (fullTitle) {
            a.setAttribute('data-title', fullTitle);
        }
        var img = document.createElement('img');
        img.src = thumbnailPath(file);
        img.alt = texts.length ? texts.join(', ') : file;
        a.appendChild(img);
        div.appendChild(a);
        for (var i = 0; i < lines.length; i++) {
            div.appendChild(document.createElement('br'));
            var small = document.createElement('small');
            small.innerHTML = lines[i];
            div.appendChild(small);
        }
        return div;
    }

    function buildGallery(gallery) {
        var galleryName = gallery.dataset.gallery || 'gallery';
        var title = sectionTitle(gallery);
        // innerHTML keeps <br> and other markup in captions
        var lines = gallery.innerHTML.split('\n');
        gallery.innerHTML = '';
        for (var i = 0; i < lines.length; i++) {
            var line = lines[i].trim();
            if (line == '' || line.charAt(0) == '#') {
                continue;
            }
            var words = line.split(/\s+/);
            if (words[0] == 'video') {
                gallery.appendChild(videoItem(htmlToText(words[1]), htmlToText(words[2]),
                                              words.slice(3).join(' ')));
            } else {
                gallery.appendChild(photoItem(htmlToText(words[0]), words.slice(1).join(' '),
                                              galleryName, title));
            }
        }
    }

    var galleries = document.querySelectorAll('.gallery');
    for (var i = 0; i < galleries.length; i++) {
        buildGallery(galleries[i]);
    }

    GLightbox({
        selector: 'a.glightbox',
        touchNavigation: true,
        loop: true
    });

})();
