"""YouTube language ids for caption tracks (DROIX).

YouTube names languages by its own ``i18nLanguages`` ids, which are not plain
BCP-47: Spanish (Spain) is ``es`` and Spanish (Latin America) ``es-419``,
Portuguese (Brazil) is ``pt`` and Portuguese (Portugal) ``pt-PT``, Simplified
Chinese is ``zh-CN``, Hebrew is ``iw``. A tag such as ``es-ES`` or ``pt-BR`` is
not one of them, so it is refused with the id to use instead rather than sent
to YouTube to fail there (after spending 400 quota units on ``captions.insert``).

``YOUTUBE_LANGUAGES`` mirrors ``i18nLanguages.list?part=snippet&hl=en_US``. It is
static so validating costs no quota and no network call.
"""

from __future__ import annotations

# id -> English name, as YouTube lists them.
YOUTUBE_LANGUAGES: dict[str, str] = {
    "af": "Afrikaans",
    "am": "Amharic",
    "ar": "Arabic",
    "as": "Assamese",
    "az": "Azerbaijani",
    "be": "Belarusian",
    "bg": "Bulgarian",
    "bn": "Bangla",
    "bs": "Bosnian",
    "ca": "Catalan",
    "cs": "Czech",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "en-GB": "English (United Kingdom)",
    "en-IN": "English (India)",
    "es": "Spanish",
    "es-419": "Spanish (Latin America)",
    "es-US": "Spanish (United States)",
    "et": "Estonian",
    "eu": "Basque",
    "fa": "Persian",
    "fi": "Finnish",
    "fil": "Filipino",
    "fr": "French",
    "fr-CA": "French (Canada)",
    "gl": "Galician",
    "gu": "Gujarati",
    "hi": "Hindi",
    "hr": "Croatian",
    "hu": "Hungarian",
    "hy": "Armenian",
    "id": "Indonesian",
    "is": "Icelandic",
    "it": "Italian",
    "iw": "Hebrew",
    "ja": "Japanese",
    "ka": "Georgian",
    "kk": "Kazakh",
    "km": "Khmer",
    "kn": "Kannada",
    "ko": "Korean",
    "ky": "Kyrgyz",
    "lo": "Lao",
    "lt": "Lithuanian",
    "lv": "Latvian",
    "mk": "Macedonian",
    "ml": "Malayalam",
    "mn": "Mongolian",
    "mr": "Marathi",
    "ms": "Malay",
    "my": "Burmese",
    "ne": "Nepali",
    "nl": "Dutch",
    "no": "Norwegian",
    "or": "Odia",
    "pa": "Punjabi",
    "pl": "Polish",
    "pt": "Portuguese (Brazil)",
    "pt-PT": "Portuguese (Portugal)",
    "ro": "Romanian",
    "ru": "Russian",
    "si": "Sinhala",
    "sk": "Slovak",
    "sl": "Slovenian",
    "sq": "Albanian",
    "sr": "Serbian",
    "sr-Latn": "Serbian (Latin)",
    "sv": "Swedish",
    "sw": "Swahili",
    "ta": "Tamil",
    "te": "Telugu",
    "th": "Thai",
    "tr": "Turkish",
    "uk": "Ukrainian",
    "ur": "Urdu",
    "uz": "Uzbek",
    "vi": "Vietnamese",
    "zh-CN": "Chinese (Simplified)",
    "zh-HK": "Chinese (Hong Kong)",
    "zh-TW": "Chinese (Traditional)",
    "zu": "Zulu",
}

_BY_LOWER = {key.lower(): key for key in YOUTUBE_LANGUAGES}

# Common BCP-47 tags that are not YouTube ids, and the id YouTube uses for them.
_SUGGESTIONS = {
    "es-es": "es",
    "pt-br": "pt",
    "zh-hans": "zh-CN",
    "zh-hans-cn": "zh-CN",
    "zh-sg": "zh-CN",
    "zh": "zh-CN",
    "zh-hant": "zh-TW",
    "zh-hant-tw": "zh-TW",
    "zh-hant-hk": "zh-HK",
    "he": "iw",
    "he-il": "iw",
    "nb": "no",
    "nn": "no",
    "en-us": "en",
    "fr-fr": "fr",
    "de-de": "de",
    "it-it": "it",
    "ja-jp": "ja",
    "ru-ru": "ru",
    "ro-ro": "ro",
    "es-mx": "es-419",
    "tl": "fil",
    "sr-cyrl": "sr",
}


class InvalidYouTubeLanguageError(ValueError):
    """A language tag YouTube does not accept; the message names the id to use."""


def normalize_youtube_language(value) -> str:
    """The canonical YouTube id for ``value`` (case and ``_`` tolerated).

    Raises :class:`InvalidYouTubeLanguageError` for anything else, with a
    suggestion when one is known: ``es-ES`` → ``es``, ``pt-BR`` → ``pt``,
    ``zh-Hans`` → ``zh-CN``.
    """
    raw = str(value or "").strip()
    if not raw:
        raise InvalidYouTubeLanguageError("A caption language is required (a YouTube language id such as 'en').")
    key = raw.replace("_", "-").lower()
    if key in _BY_LOWER:
        return _BY_LOWER[key]
    suggestion = _SUGGESTIONS.get(key)
    if suggestion is None:
        base = key.split("-", 1)[0]
        suggestion = _BY_LOWER.get(base)
    hint = f" Use '{suggestion}'." if suggestion else " See YouTube's i18nLanguages list."
    raise InvalidYouTubeLanguageError(f"'{raw}' isn't a YouTube language id.{hint}")


def youtube_language_name(language_id: str) -> str:
    return YOUTUBE_LANGUAGES.get(language_id, language_id)
