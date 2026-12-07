'use strict';

const fs = require('node:fs');
const vm = require('node:vm');

// Loads chart-engine.js into a vm context with minimal DOM and uPlot stand-ins.
module.exports = function chartEngineContext({width = 600, height = 300, extra = {}} = {}) {
    const element = () => ({tagName: 'DIV', style: {}, children: [], offsetWidth: width, offsetHeight: height,
        closest: () => null, addEventListener() {}, appendChild(c) { this.children.push(c); }});
    const elements = new Map();
    function Chart(options, data) {
        Object.assign(this, {options, series: options.series, data, root: element(), destroy() {},
            setSeries(idx, opts) { Object.assign(this.series[idx], opts); }});
    }
    Chart.prototype.setScale = function(key) {
        this.options.plugins.forEach(p => ((p.hooks || {}).setScale || []).forEach(hook => hook(this, key)));
    };
    Chart.paths = {bars: () => () => {}, stepped: () => () => {}};
    const context = {
        document: {
            getElementById(id) { if (!elements.has(id)) elements.set(id, element()); return elements.get(id); },
            createElement: element,
            documentElement: {getAttribute: () => 'dark'},
        },
        uPlot: Chart, T: {}, setTimeout: fn => fn(), clearTimeout() {},
        ResizeObserver: class { observe() {} disconnect() {} },
        ...extra,
    };
    context.window = context;
    vm.runInNewContext(fs.readFileSync('app/static/js/chart-engine.js', 'utf8'), context);
    return context;
};
