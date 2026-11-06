from takecut.models import AppConfig, HeadlineSettings, Settings


def test_from_dict_of_partial_keeps_defaults():
    assert Settings.from_dict({}) == Settings()
    assert Settings.from_dict({"headline": {"enabled": True}}).headline.bg_color == "#FFFFFF"
    assert AppConfig.from_dict({}) == AppConfig()


def test_headline_bg_color_explicit_none_and_empty():
    assert HeadlineSettings.from_dict({"bg_color": ""}).bg_color == ""
    assert HeadlineSettings.from_dict({"bg_color": "none"}).bg_color == ""
    assert HeadlineSettings.from_dict({"bg_color": "#ffe500"}).bg_color == "#FFE500"
    assert HeadlineSettings.from_dict({"bg_color": "garbage"}).bg_color == "#FFFFFF"
    s = Settings().merged({"headline": {"bg_color": ""}})
    assert s.headline.bg_color == ""
    assert Settings.from_dict(s.to_dict()).headline.bg_color == ""
