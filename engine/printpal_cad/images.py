"""Reference images from the CAD app (file paths or data URLs) as compact JPEG
data URLs: small enough for the request limit, large enough to read a drawing."""
import base64
import io
import os

MAX_SIDE = 1568
MAX_INPUT_BYTES = 40 * 1024 * 1024


class ImageError(ValueError):
    pass


def prepare(item):
    from PIL import Image, ImageOps
    if isinstance(item, str) and item.startswith('data:image/'):
        try:
            raw = base64.b64decode(item.split(',', 1)[1])
        except Exception:  # noqa: BLE001
            raise ImageError('An attached image could not be read.') from None
    else:
        path = os.fspath(item)
        if not os.path.isfile(path):
            raise ImageError(f'Image not found: {os.path.basename(path)}')
        if os.path.getsize(path) > MAX_INPUT_BYTES:
            raise ImageError(f'{os.path.basename(path)} is larger than 40 MB.')
        with open(path, 'rb') as f:
            raw = f.read()
    try:
        img = Image.open(io.BytesIO(raw))
        img = ImageOps.exif_transpose(img)
        if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
            bg = Image.new('RGB', img.size, (255, 255, 255))
            bg.paste(img.convert('RGBA'), mask=img.convert('RGBA').split()[-1])
            img = bg
        img = img.convert('RGB')
        img.thumbnail((MAX_SIDE, MAX_SIDE))
    except Exception:  # noqa: BLE001
        raise ImageError('An attached file is not an image PrintPal can read (use PNG, JPEG or WebP).') from None
    buf = io.BytesIO()
    img.save(buf, 'JPEG', quality=85, optimize=True)
    return 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')
