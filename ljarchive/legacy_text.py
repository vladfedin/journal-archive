"""Read pre-Unicode LJ text while retaining the exact bytes in the source JSON."""
import base64
from functools import lru_cache
import re

import chardet


def source_bytes(value):
    if not isinstance(value, dict) or value.get('encoding_unknown') is not True:
        return None
    try:
        raw = base64.b64decode(value['base64'], validate=True)
    except (KeyError, TypeError, ValueError):
        return None
    return None if re.search(rb'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', raw) else raw


@lru_cache(maxsize=64)
def detected_codec(sample):
    guesses = chardet.detect_all(sample)
    best = guesses[0]
    codec = (best.get('encoding') or '').lower()
    if best['confidence'] < .80 or codec not in ('windows-1251', 'koi8-r', 'ibm866', 'maccyrillic'):
        return None
    # Mac and Windows share most lowercase letters. A near-tied guess can
    # introduce typographic symbols where the other decoding preserves letters.
    if codec in ('maccyrillic', 'windows-1251'):
        candidates = {row['encoding'].lower() for row in guesses if row['encoding']
                      and row['confidence'] >= max(.80, best['confidence'] - .04)}
        if {'maccyrillic', 'windows-1251'} <= candidates:
            mac = len(re.findall(r'[А-яЁё]', sample.decode('mac_cyrillic')))
            win = len(re.findall(r'[А-яЁё]', sample.decode('cp1251', errors='replace')))
            if mac != win:
                codec = 'windows-1251' if win > mac else 'maccyrillic'
    letters = ''.join(re.findall(r'[А-яЁё]', sample.decode(codec, errors='replace')))
    if len(letters) < 4 or (len(letters) < 20 and (letters.isupper() or letters.islower())):
        return None
    return codec


def decode_field(value):
    raw = source_bytes(value)
    if raw is None:
        return None, None
    try:
        return raw.decode('utf-8'), 'utf-8'
    except UnicodeDecodeError:
        pass
    codec = detected_codec(raw[:32768])
    if codec:
        try:
            return raw.decode(codec), codec
        except UnicodeDecodeError:
            pass
    return None, None


def readable(value):
    return decode_field(value)[0] if isinstance(value, dict) else value


def subject_value(record):
    value = record.get('subject')
    if not isinstance(value, dict):
        return value
    text, _ = decode_field(value)
    letters = ''.join(re.findall(r'[А-яЁё]', text or ''))
    # Case-swapped KOI8 and Windows capitals can both score highly even for
    # long headlines. The prose of the same entry is better evidence here.
    if text is None or letters.islower() or letters.isupper():
        _, codec = decode_field(record.get('event', record.get('body')))
        if codec:
            raw = source_bytes(value)
            if raw is not None:
                try:
                    return raw.decode(codec)
                except UnicodeDecodeError:
                    pass
        elif letters.islower() or letters.isupper():
            return value
    return value if text is None else text


def unresolved_entries(entries):
    return [entry['itemid'] for entry in entries
            if (isinstance(entry.get('event'), dict) and readable(entry['event']) is None)
            or isinstance(subject_value(entry), dict)]


def encoding_issue(count):
    return f'Не определена кодировка {count} записей. Исходные байты сохранены в JSON (base64).'
