/* Settings composition and the explicit boundary for template/module handlers. */
(function(S) {
    'use strict';
    var navigation;
    var form = S.form({state: S.state, showsSaveFooter: function() { return navigation.showsSaveFooter(); },
        revealField: function(field) { navigation.revealField(field); }});
    var tokens = S.tokens({showToast: form.showToast});
    var connections = S.connections({getFormData: form.getFormData, showTestResult: form.showTestResult});
    var backups = S.backups({showToast: form.showToast, showTestResult: form.showTestResult});
    var themes = S.themes({showToast: form.showToast, guardUnsaved: form.guardUnsaved, saveInstantly: form.saveInstantly});
    var smartCapture = S.smart_capture({showToast: form.showToast});
    var registry = S.module_registry({showToast: form.showToast});
    var doctor = S.doctor({showTestResult: form.showTestResult});
    navigation = S.navigation({syncSaveFooter: form.syncSaveFooter, onSection: function(id, panel) {
        if (id === 'access') tokens.loadApiTokens();
        if (panel && panel.querySelector('#backup-list')) backups.loadBackupList();
        if (id === 'appearance') themes.loadThemeRegistryIfNeeded();
        else themes.cancelPreview();
        if (id === 'evidence') smartCapture.loadSmartCaptureHistory();
        if (id === 'extensions') registry.refreshModuleRegistry();
    }});
    var search = S.search({switchSection: function(id) { navigation.switchSection(id); }});
    var notifications = S.notifications({showToast: form.showToast, showTestResult: form.showTestResult,
        forEachCooldownRow: form.forEachCooldownRow, syncCard: navigation.syncCard});
    function expose(owner, names) {
        names.split(' ').forEach(function(name) { window[name] = owner[name]; });
    }
    expose(form, 'getFormData showToast');
    expose(navigation, 'switchSection toggleCardCollapse');
    expose(tokens, 'createApiToken copyToken');
    expose(connections, 'onIspChange testModem testMqtt testSpeedtest clearSpeedtestCache testNotifications');
    expose(backups, 'downloadBackup backupNow openBrowseModal closeBrowseModal selectBrowsePath validateSettingsRestore restoreFromSettings deleteHistoryBefore');
    expose(themes, 'toggleThemeFromAppearance applyFontToggle previewTheme cancelPreview applyPreviewedTheme applyTheme refreshRegistry');
    expose(notifications, 'subscribePwaPush unsubscribePwaPush');
    expose(registry, 'refreshModuleRegistry');
    expose(doctor, 'runDoctorCheck');
    document.addEventListener('DOMContentLoaded', function() {
        if (typeof lucide !== 'undefined') lucide.createIcons();
        [themes, connections, backups, notifications, smartCapture, form, navigation, search].forEach(function(owner) { owner.init(); });
    });
})(DOCSightSettings);
