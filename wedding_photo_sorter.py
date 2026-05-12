#!/usr/bin/env python3
"""
Свадебный фото-сортировщик
==========================
Автоматически находит дубликаты, оценивает качество и копирует
лучшие фотографии в папку 'Лучшие'.

Требования:
    pip install Pillow imagehash piexif tqdm

Использование:
    python wedding_photo_sorter.py                        # текущая папка
    python wedding_photo_sorter.py /путь/к/фотографиям
    python wedding_photo_sorter.py /путь --window 15      # окно 15 секунд
    python wedding_photo_sorter.py /путь --dry-run        # только показать, без копирования
"""

import os
import sys
import shutil
import argparse
import json
import csv
from datetime import datetime
from pathlib import Path
from collections import defaultdict

try:
    from PIL import Image, ImageStat
    import imagehash
    import piexif
    from tqdm import tqdm
except ImportError:
    print("Устанавливаю необходимые библиотеки...")
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install",
                           "Pillow", "imagehash", "piexif", "tqdm", "-q"])
    from PIL import Image, ImageStat
    import imagehash
    import piexif
    from tqdm import tqdm


SUPPORTED_EXT = {'.jpg', '.jpeg', '.png', '.heic', '.tiff', '.tif', '.webp', '.bmp'}
SCORE_GRADES = {80: 'A', 60: 'B', 40: 'C', 0: 'D'}


# ─── Оценка качества ────────────────────────────────────────────────────────

def score_photo(path: Path, img: Image.Image) -> dict:
    """
    Оценивает фото по нескольким критериям. Возвращает score 0-100 и детали.
    """
    scores = {}

    # 1. Резкость (Laplacian variance через пиксельный контраст)
    gray = img.convert('L')
    stat = ImageStat.Stat(gray)
    # Оцениваем через среднеквадратическое отклонение яркости как прокси резкости
    sharpness_proxy = stat.stddev[0]
    scores['sharpness'] = min(30, int(sharpness_proxy / 3))  # до 30 баллов

    # 2. Экспозиция (яркость близкая к среднему — хорошая экспозиция)
    mean_brightness = stat.mean[0]
    # Идеальная яркость 100-160 из 255
    if 90 <= mean_brightness <= 170:
        scores['exposure'] = 20
    elif 60 <= mean_brightness <= 200:
        scores['exposure'] = 12
    else:
        scores['exposure'] = 4  # пересвет или недоэкспозиция

    # 3. Разрешение (мегапиксели)
    mp = (img.width * img.height) / 1_000_000
    if mp >= 20:
        scores['resolution'] = 20
    elif mp >= 12:
        scores['resolution'] = 16
    elif mp >= 6:
        scores['resolution'] = 10
    elif mp >= 2:
        scores['resolution'] = 5
    else:
        scores['resolution'] = 0

    # 4. Соотношение сторон (классические фото-пропорции)
    ratio = img.width / img.height
    if 1.3 <= ratio <= 1.8 or 0.55 <= ratio <= 0.77:  # 3:2, 4:3, портрет
        scores['ratio'] = 15
    elif 1.0 <= ratio <= 2.0 or 0.5 <= ratio <= 1.0:
        scores['ratio'] = 8
    else:  # квадрат или экзотика
        scores['ratio'] = 4

    # 5. Бонусы по имени файла
    name_lower = path.stem.lower()
    bonus = 0
    if any(kw in name_lower for kw in ['edit', 'select', 'best', 'good', 'pick']):
        bonus += 8
    if any(kw in name_lower for kw in ['_1', '_01', 'a']):
        bonus -= 3
    scores['name_bonus'] = max(-5, min(10, bonus))

    total = sum(scores.values())
    total = max(0, min(100, total))

    grade = 'D'
    for threshold, g in sorted(SCORE_GRADES.items(), reverse=True):
        if total >= threshold:
            grade = g
            break

    return {
        'score': total,
        'grade': grade,
        'details': scores
    }


# ─── EXIF время ─────────────────────────────────────────────────────────────

def get_exif_datetime(path: Path):
    """Извлекает дату/время съёмки из EXIF. Возвращает timestamp или None."""
    try:
        exif_data = piexif.load(str(path))
        for ifd in ('Exif', '0th'):
            for tag in (piexif.ExifIFD.DateTimeOriginal, piexif.ExifIFD.DateTimeDigitized):
                try:
                    val = exif_data.get(ifd, {}).get(tag)
                    if val:
                        dt_str = val.decode('utf-8') if isinstance(val, bytes) else val
                        dt = datetime.strptime(dt_str, '%Y:%m:%d %H:%M:%S')
                        return dt.timestamp()
                except Exception:
                    pass
    except Exception:
        pass
    # Fallback: время изменения файла
    return path.stat().st_mtime


# ─── Группировка дубликатов ─────────────────────────────────────────────────

def group_duplicates(photos: list, window_sec: int = 10, hash_threshold: int = 15) -> list:
    """
    Группирует фото по времени (EXIF) + визуальному сходству (perceptual hash).
    
    photos: список dict с ключами 'path', 'time', 'hash'
    Возвращает список групп (каждая группа — список фото).
    """
    # Сортируем по времени
    photos_sorted = sorted(photos, key=lambda p: p['time'])
    groups = []
    used = set()

    for i, photo in enumerate(photos_sorted):
        if i in used:
            continue
        group = [photo]
        used.add(i)

        for j in range(i + 1, len(photos_sorted)):
            if j in used:
                continue
            candidate = photos_sorted[j]
            time_diff = abs(photo['time'] - candidate['time'])
            if time_diff > window_sec:
                break  # дальше все ещё позже, нет смысла проверять
            hash_diff = photo['hash'] - candidate['hash']
            if hash_diff <= hash_threshold:
                group.append(candidate)
                used.add(j)

        groups.append(group)

    return groups


# ─── Основная логика ─────────────────────────────────────────────────────────

def process_folder(folder: Path, window_sec: int, dry_run: bool, verbose: bool):
    print(f"\n📁 Папка: {folder}")
    print(f"⏱  Окно дубликатов: {window_sec} сек\n")

    # Сбор файлов
    image_files = sorted([
        f for f in folder.iterdir()
        if f.is_file() and f.suffix.lower() in SUPPORTED_EXT
    ])

    if not image_files:
        print("❌ Фотографии не найдены.")
        return

    print(f"Найдено файлов: {len(image_files)}\n")

    # Загрузка и анализ
    photos = []
    print("Анализирую фотографии...")
    for path in tqdm(image_files, unit='фото'):
        try:
            img = Image.open(path)
            img.load()
            phash = imagehash.phash(img)
            exif_time = get_exif_datetime(path)
            quality = score_photo(path, img)
            photos.append({
                'path': path,
                'time': exif_time,
                'hash': phash,
                'score': quality['score'],
                'grade': quality['grade'],
                'details': quality['details'],
                'width': img.width,
                'height': img.height,
                'size_kb': path.stat().st_size // 1024,
            })
            img.close()
        except Exception as e:
            if verbose:
                print(f"  ⚠️  Пропущен {path.name}: {e}")

    if not photos:
        print("❌ Не удалось обработать ни одного файла.")
        return

    # Группировка
    print(f"\nГруппирую дубликаты (окно {window_sec}с)...")
    groups = group_duplicates(photos, window_sec=window_sec)

    # Выбор победителей
    results = []
    for g_idx, group in enumerate(groups):
        winner = max(group, key=lambda p: p['score'])
        for photo in group:
            photo['group'] = g_idx + 1
            photo['group_size'] = len(group)
            photo['is_winner'] = (photo is winner)
            photo['status'] = (
                'уникальное' if len(group) == 1
                else 'лучшее' if photo['is_winner']
                else 'дубликат'
            )
            results.append(photo)

    # Статистика
    total = len(results)
    dup_groups = [g for g in groups if len(g) > 1]
    winners = [p for p in results if p['is_winner']]
    duplicates = [p for p in results if p['status'] == 'дубликат']

    print(f"\n{'─'*50}")
    print(f"  Всего фото:          {total}")
    print(f"  Групп дубликатов:    {len(dup_groups)}")
    print(f"  Дубликатов:          {len(duplicates)}")
    print(f"  Уникальных:          {len([g for g in groups if len(g)==1])}")
    print(f"  Сохраняется:         {len(winners)}")
    grade_counts = defaultdict(int)
    for p in winners:
        grade_counts[p['grade']] += 1
    for grade in ['A', 'B', 'C', 'D']:
        if grade_counts[grade]:
            print(f"    Оценка {grade}:          {grade_counts[grade]} фото")
    print(f"{'─'*50}\n")

    if dry_run:
        print("🔍 Режим dry-run: файлы НЕ копируются.\n")
        _print_preview(groups, verbose)
    else:
        _copy_winners(folder, winners)

    _save_report(folder, results)
    print("\n✅ Готово!")


def _print_preview(groups, verbose):
    print("Предварительный просмотр:\n")
    for group in groups:
        if len(group) == 1:
            p = group[0]
            print(f"  [{p['grade']}{p['score']:3d}] {p['path'].name}")
        else:
            print(f"  Группа ({len(group)} фото):")
            for p in sorted(group, key=lambda x: -x['score']):
                marker = '★ ЛУЧШЕЕ' if p['is_winner'] else '  дубликат'
                print(f"    [{p['grade']}{p['score']:3d}] {marker:12s} {p['path'].name}")
            print()


def _copy_winners(folder: Path, winners: list):
    best_folder = folder / 'Лучшие'
    best_folder.mkdir(exist_ok=True)

    # Папки по оценке
    for grade in ['A', 'B', 'C', 'D']:
        (best_folder / f'Оценка_{grade}').mkdir(exist_ok=True)

    print(f"Копирую лучшие фото в: {best_folder}\n")
    for photo in tqdm(winners, unit='фото'):
        grade_folder = best_folder / f"Оценка_{photo['grade']}"
        dest = grade_folder / photo['path'].name

        # Если файл уже есть — добавляем суффикс
        counter = 1
        while dest.exists():
            dest = grade_folder / f"{photo['path'].stem}_{counter}{photo['path'].suffix}"
            counter += 1

        shutil.copy2(photo['path'], dest)

    print(f"\nСкопировано {len(winners)} фото.")
    print(f"Структура папки '{best_folder.name}':")
    for grade in ['A', 'B', 'C', 'D']:
        gf = best_folder / f'Оценка_{grade}'
        count = len(list(gf.iterdir()))
        if count:
            stars = '★' * (4 - ['A','B','C','D'].index(grade))
            print(f"  {stars} Оценка_{grade}/  → {count} фото")


def _save_report(folder: Path, results: list):
    report_path = folder / 'photo_report.csv'
    with open(report_path, 'w', newline='', encoding='utf-8-sig') as f:
        writer = csv.DictWriter(f, fieldnames=[
            'файл', 'группа', 'размер_группы', 'статус',
            'оценка', 'балл', 'ширина', 'высота', 'размер_кб', 'время'
        ])
        writer.writeheader()
        for p in sorted(results, key=lambda x: x['group']):
            t = datetime.fromtimestamp(p['time']).strftime('%Y-%m-%d %H:%M:%S') if p['time'] else ''
            writer.writerow({
                'файл': p['path'].name,
                'группа': p['group'],
                'размер_группы': p['group_size'],
                'статус': p['status'],
                'оценка': p['grade'],
                'балл': p['score'],
                'ширина': p['width'],
                'высота': p['height'],
                'размер_кб': p['size_kb'],
                'время': t,
            })
    print(f"Отчёт сохранён: {report_path.name}")


# ─── CLI ─────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description='Свадебный фото-сортировщик — автоматический отбор лучших кадров',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Примеры:
  python wedding_photo_sorter.py
  python wedding_photo_sorter.py /Volumes/Photos/Wedding
  python wedding_photo_sorter.py ./свадьба --window 5 --dry-run
  python wedding_photo_sorter.py ./свадьба --window 30 --verbose
        """
    )
    parser.add_argument('folder', nargs='?', default='.', help='Папка с фотографиями (по умолчанию: текущая)')
    parser.add_argument('--window', '-w', type=int, default=10, metavar='СЕК',
                        help='Временное окно для дубликатов в секундах (по умолчанию: 10)')
    parser.add_argument('--threshold', '-t', type=int, default=15, metavar='N',
                        help='Порог хэш-расстояния для визуального сходства 0-64 (по умолчанию: 15)')
    parser.add_argument('--dry-run', '-n', action='store_true',
                        help='Только показать результат, без копирования файлов')
    parser.add_argument('--verbose', '-v', action='store_true',
                        help='Подробный вывод ошибок и предупреждений')

    args = parser.parse_args()
    folder = Path(args.folder).resolve()

    if not folder.exists():
        print(f"❌ Папка не найдена: {folder}")
        sys.exit(1)

    print("╔══════════════════════════════════════╗")
    print("║   Свадебный фото-сортировщик  📷✨   ║")
    print("╚══════════════════════════════════════╝")

    process_folder(
        folder=folder,
        window_sec=args.window,
        dry_run=args.dry_run,
        verbose=args.verbose,
    )


if __name__ == '__main__':
    main()
