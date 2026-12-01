"""One line in the runtime context says where the file tools put a bare file name; it is off unless switched on."""


def test_off_by_default_the_context_is_unchanged(engine):
    assert engine.ENVIRONMENT_FACTS is False
    assert "- Files:" not in engine.render_runtime_context()


def test_on_it_names_the_system_and_the_default_folder(engine, monkeypatch):
    base = engine.render_runtime_context()
    monkeypatch.setattr(engine, "ENVIRONMENT_FACTS", True)
    text = engine.render_runtime_context()
    assert text.startswith(base.rstrip("\n").split("\n")[0])
    assert "- Files: this computer runs" in text
    assert str(engine.ARTIFACTS_ROOT) in text
    assert text.count("- Files:") == 1


def test_the_system_name_follows_the_platform(engine, monkeypatch):
    for platform, name in (("win32", "Windows"), ("darwin", "macOS"), ("linux", "Linux")):
        monkeypatch.setattr(engine.sys, "platform", platform)
        assert f"runs {name}." in engine._environment_facts_line()
