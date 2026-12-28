import pytest

from aniworld.web import quality




@pytest.mark.parametrize(
    "name, language",
    [
        ("Detroit.Metal.City.S01E01.German.Subbed.AAC.400p.WebRip.x264-Mo.mp4", "German Sub"),
        ("One Piece S00E46 - One Piece Movie_ Red [Movie] Ger Sub.mp4", "German Sub"),
        ("Spare Me Great Lord S02E11 Ger Eng Sub AAC 1080p.mkv", "German Sub"),
        ("Show.S01E01.German.DL.1080p.WEB.x264.mkv", "German Dub"),
        ("Show.S01E01.English.Subbed.720p.mkv", "English Sub"),
        ("Gerald S01E01.mkv", None),
        ("Naruto S01E001.mkv", None),
    ],
)
def test_a_release_name_tells_its_language(name, language):
    assert quality.language_in_name(name) == language
