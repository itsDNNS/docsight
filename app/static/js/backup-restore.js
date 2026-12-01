/* Check and restore a backup archive; shared by the setup and the backup settings. */
(function(root) {
    'use strict';

    function upload(path, file) {
        var form = new FormData();
        form.append('file', file);
        return fetch(docsightUrl(path), {method: 'POST', body: form}).then(function(response) {
            // A proxy or an expired sign-in can answer with an HTML page instead of JSON.
            return response.json().catch(function() { throw new Error('HTTP ' + response.status); });
        });
    }

    /* Writes the archive's version, date and table sizes; labels are {version, date, tables}. */
    function describe(container, meta, labels, formatDate) {
        container.replaceChildren();
        var rows = [[labels.version, meta.app_version || '?'], [labels.date, meta.timestamp ? formatDate(meta.timestamp) : '?']];
        if (meta.tables && Object.keys(meta.tables).length) {
            rows.push([labels.tables, Object.keys(meta.tables).map(function(key) {
                return key + ': ' + meta.tables[key];
            }).join(', ')]);
        }
        rows.forEach(function(row, index) {
            if (index) container.appendChild(document.createElement('br'));
            var label = document.createElement('strong');
            label.textContent = row[0] + ':';
            container.appendChild(label);
            container.appendChild(document.createTextNode(' ' + row[1]));
        });
    }

    root.DOCSightRestore = {
        validate: function(file) { return upload('/api/restore/validate', file); },
        restore: function(file) { return upload('/api/restore', file); },
        describe: describe
    };
})(window);
