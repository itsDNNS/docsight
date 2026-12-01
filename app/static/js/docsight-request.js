/* Without an admin password DOCSight accepts a change from a browser only with this header, which
   no other website can make a browser send (see refuse_cross_site_writes). DOCSight's own pages,
   and the modules on them, send it with every change to DOCSight itself. */
(function() {
    'use strict';
    var nativeFetch = window.fetch;
    window.fetch = function(input, init) {
        try {
            var request = new Request(input, init);
            if (!/^(GET|HEAD)$/.test(request.method) && new URL(request.url).origin === window.location.origin) {
                request.headers.set('X-DOCSight-Request', '1');
            }
            return nativeFetch.call(window, request);
        } catch (error) {
            return Promise.reject(error);  // as fetch itself reports a bad request
        }
    };
})();
