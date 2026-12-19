import os
import re
from datetime import datetime
from PIL import Image, ImageOps
from send2trash import send2trash

NON_WEBP_IMAGE_EXTS = {
    '.png', '.jpg', '.jpeg', '.bmp', '.gif',
    '.tiff', '.tif', '.jfif', '.avif', '.heic', '.heif'
}
WEBP_QUALITY = 80
WEBP_METHOD = 6

def slugify(text):
    # lowercase
    text = text.lower()
    # hapus karakter selain huruf, angka, dan spasi
    text = re.sub(r'[^a-z0-9\s-]', '', text)
    # ganti spasi dan dash berlebih jadi satu dash
    text = re.sub(r'[\s-]+', '-', text)
    return text.strip('-')

def convert_images_to_webp(folder_path):
    entries = sorted(os.listdir(folder_path))
    non_webp_files = []
    webp_files = []

    for name in entries:
        full_path = os.path.join(folder_path, name)
        if not os.path.isfile(full_path):
            continue
        ext = os.path.splitext(name)[1].lower()
        if ext in NON_WEBP_IMAGE_EXTS:
            non_webp_files.append(name)
        elif ext == '.webp':
            webp_files.append(name)

    if not non_webp_files:
        return

    use_prefix = (len(non_webp_files) + len(webp_files)) > 1
    prefix_idx = 1

    for src_name in non_webp_files:
        src_path = os.path.join(folder_path, src_name)

        if not use_prefix:
            dst_name = "cover.webp"
        else:
            dst_name = f"{prefix_idx}-cover.webp"
            while os.path.exists(os.path.join(folder_path, dst_name)):
                prefix_idx += 1
                dst_name = f"{prefix_idx}-cover.webp"
            prefix_idx += 1

        dst_path = os.path.join(folder_path, dst_name)

        try:
            old_size_kb = os.path.getsize(src_path) / 1024
            with Image.open(src_path) as img:
                img = ImageOps.exif_transpose(img)
                if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
                    img = img.convert('RGBA')
                elif img.mode != 'RGB':
                    img = img.convert('RGB')

                img.save(dst_path, format='WEBP', quality=WEBP_QUALITY, method=WEBP_METHOD)

            if os.path.exists(dst_path) and os.path.getsize(dst_path) > 0:
                new_size_kb = os.path.getsize(dst_path) / 1024
                send2trash(src_path)
                print(f"  Converted: {src_name} ({old_size_kb:.1f} KB) -> {dst_name} ({new_size_kb:.1f} KB) [trashed original]")
            else:
                print(f"  [ERROR] Gagal membuat file webp valid: {dst_path}")
        except Exception as exc:
            print(f"  [ERROR] Gagal convert {src_name}: {exc}")

def rename_folders(base_path):
    if not os.path.exists(base_path):
        print("Path tidak ditemukan")
        return

    for folder_name in os.listdir(base_path):
        old_path = os.path.join(base_path, folder_name)

        if os.path.isdir(old_path):
            clean_name = slugify(folder_name)

            # timestamp unik
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")

            new_name = f"{clean_name}-{timestamp}"
            new_path = os.path.join(base_path, new_name)

            # hindari konflik nama
            counter = 1
            while os.path.exists(new_path):
                new_name = f"{clean_name}-{timestamp}-{counter}"
                new_path = os.path.join(base_path, new_name)
                counter += 1

            os.rename(old_path, new_path)
            print(f"Renamed: {folder_name} -> {new_name}")
            convert_images_to_webp(new_path)

if __name__ == "__main__":
    # base_path = input("Masukkan path folder: ").strip()
    list_base_path = [
        r"c:\Users\Nasrul Wahabi\Downloads\Music\UPLOAD\1-indopride",
        r"c:\Users\Nasrul Wahabi\Downloads\Music\UPLOAD\2-Anisong",
        r"C:\Users\Nasrul Wahabi\Downloads\Music\UPLOAD\3-jowomletre",
        r"C:\Users\Nasrul Wahabi\Downloads\Music\UPLOAD\4-worldwide",
        r"C:\Users\Nasrul Wahabi\Downloads\Music\UPLOAD\5-instrumental"
    ]
    for base_path in list_base_path:
        rename_folders(base_path)