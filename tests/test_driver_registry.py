import logging

import pytest
from app.drivers.registry import DriverRegistry, UnavailableDriver
from app.drivers.base import ModemDriver
from app.modem_diagnosis import UnavailableDriverError, public_message


class FakeDriver(ModemDriver):
    def login(self): pass
    def get_docsis_data(self): return {}
    def get_device_info(self): return {}
    def get_connection_info(self): return {}


class FlagDriver(FakeDriver):
    def __init__(self, url, user, password, *, force_mode=False):
        super().__init__(url, user, password)
        self.force_mode = force_mode


class TestDriverRegistry:
    def setup_method(self):
        self.reg = DriverRegistry()

    def test_register_and_load_builtin(self):
        self.reg.register_builtin("fake", "tests.test_driver_registry.FakeDriver", "Fake Modem")
        driver = self.reg.load_driver("fake", "http://x", "u", "p")
        assert isinstance(driver, FakeDriver)

    def test_load_builtin_passes_init_kwargs(self):
        self.reg.register_builtin(
            "flagged",
            "tests.test_driver_registry.FlagDriver",
            "Flagged Modem",
            init_kwargs={"force_mode": True},
        )

        driver = self.reg.load_driver("flagged", "http://x", "u", "p")

        assert isinstance(driver, FlagDriver)
        assert driver.force_mode is True

    def test_unknown_type_raises(self):
        with pytest.raises(ValueError, match="Unknown modem_type"):
            self.reg.load_driver("nonexistent", "http://x", "u", "p")

    @pytest.mark.parametrize("modem_type, class_path, init_kwargs, message", [
        ("https://user:secret@modem.example/x", None, None,
         "Modem driver unregistered modem type is unavailable (ValueError)"),
        ("broken", "tests.no_such_module.Driver", None, "Modem driver broken is unavailable (ModuleNotFoundError)"),
        ("broken", "tests.test_driver_registry.FakeDriver", {"force_mode": True},
         "Modem driver broken is unavailable (TypeError)"),
    ])
    def test_polling_load_failure_logs_only_a_registered_type_and_the_exception(
        self, caplog, modem_type, class_path, init_kwargs, message,
    ):
        if class_path:
            self.reg.register_builtin(modem_type, class_path, "Broken", init_kwargs=init_kwargs)
        driver = self.reg.load_for_polling(modem_type, "http://x", "u", "p")
        assert isinstance(driver, UnavailableDriver)
        assert caplog.record_tuples == [("docsis.drivers.registry", logging.WARNING, message)]
        with pytest.raises(UnavailableDriverError) as raised:
            driver.login()
        raised.value.modem_stage = "login"
        assert public_message(raised.value) == (
            "Configured modem driver is unavailable. Check Extensions and the DOCSight log."
        )

    def test_get_available_drivers_sorted(self):
        self.reg.register_builtin("bbb", "tests.test_driver_registry.FakeDriver", "BBB Modem")
        self.reg.register_builtin("aaa", "tests.test_driver_registry.FakeDriver", "AAA Modem")
        result = self.reg.get_available_drivers()
        assert result == [("aaa", "AAA Modem"), ("bbb", "BBB Modem")]

    def test_has_driver(self):
        assert not self.reg.has_driver("fake")
        self.reg.register_builtin("fake", "tests.test_driver_registry.FakeDriver", "Fake")
        assert self.reg.has_driver("fake")

    def test_registered_builtin_keys_are_the_only_available_driver_keys(self):
        self.reg.register_builtin("fake", "tests.test_driver_registry.FakeDriver", "Fake")
        assert self.reg.get_all_type_keys() == {"fake"}


    @pytest.mark.parametrize("hints", [None, {}, {"default_user": "community"}])
    def test_matching_key_override_inherits_or_replaces_hints(self, hints):
        builtin_hints = {"default_user": "builtin", "needs_password": True}
        self.reg.register_builtin(
            "flagged", "tests.test_driver_registry.FlagDriver", "Builtin",
            hints=builtin_hints, init_kwargs={"force_mode": True},
        )
        app_registry = self.reg.copy_builtins()
        app_registry.register_module_driver("flagged", FakeDriver, "Community", hints)
        assert app_registry.get_available_drivers() == [("flagged", "Community")]
        assert app_registry.get_driver_hints()["flagged"] == (hints or builtin_hints)
        assert not app_registry.is_builtin("flagged")
        driver = app_registry.load_driver("flagged", "http://example.invalid", "user", "password")
        assert type(driver) is FakeDriver
        assert (driver._url, driver._user, driver._password) == (
            "http://example.invalid", "user", "password")
        assert self.reg.is_builtin("flagged")
        assert self.reg.get_available_drivers() == [("flagged", "Builtin")]
        assert self.reg.get_driver_hints()["flagged"] == builtin_hints
        assert self.reg.load_driver("flagged", "", "", "").force_mode is True
        if hints:
            hints["default_user"] = "changed"
            assert app_registry.get_driver_hints()["flagged"]["default_user"] == "community"
        with pytest.raises(ValueError, match="already registered"):
            app_registry.register_module_driver("flagged", FlagDriver, "Duplicate")


class TestGenericDriver:
    def setup_method(self):
        from app.drivers.generic import GenericDriver
        self.driver = GenericDriver("http://x", "", "")

    def test_login_is_noop(self):
        self.driver.login()  # should not raise

    def test_get_docsis_data_returns_valid_structure(self):
        data = self.driver.get_docsis_data()
        assert "channelDs" in data
        assert "channelUs" in data
        assert "docsis30" in data["channelDs"]
        assert "docsis31" in data["channelDs"]
        assert data["channelDs"]["docsis30"] == []
        assert data["channelDs"]["docsis31"] == []

    def test_get_device_info_returns_dict(self):
        info = self.driver.get_device_info()
        assert info["model"] == "Generic Router"
        assert "sw_version" in info

    def test_get_connection_info_returns_dict(self):
        info = self.driver.get_connection_info()
        assert isinstance(info, dict)


class TestSetupCatalog:
    def _registry(self):
        registry = DriverRegistry()
        registry.register_builtin("b", "x.B", "Zeta B1", hints={"manufacturer": "Zeta", "region": "DE"})
        registry.register_builtin("a", "x.A", "alpha A1", hints={"manufacturer": "alpha"})
        registry.register_builtin("c", "x.C", "Zeta A2", hints={"manufacturer": "Zeta"})
        registry.register_builtin("generic", "x.G", "Generic Router (No DOCSIS)")
        registry.register_module_driver("community", FakeDriver, "Community Modem")
        return registry

    def test_groups_by_manufacturer_without_the_generic_router(self):
        catalog = self._registry().get_setup_catalog(other_label="Weitere")
        assert [group["manufacturer"] for group in catalog] == ["alpha", "Zeta", "Weitere"]
        assert [model["key"] for model in catalog[1]["models"]] == ["c", "b"]
        assert catalog[1]["models"][1] == {"key": "b", "name": "Zeta B1", "region": "DE"}
        assert catalog[2]["models"] == [{"key": "community", "name": "Community Modem", "region": ""}]

    def test_every_builtin_modem_has_a_manufacturer(self):
        from app.drivers import driver_registry
        catalog = driver_registry.get_setup_catalog(other_label="Other")
        assert "Other" not in [group["manufacturer"] for group in catalog]
        keys = {model["key"] for group in catalog for model in group["models"]}
        assert keys == {key for key, _ in driver_registry.get_available_drivers()} - {"generic"}
