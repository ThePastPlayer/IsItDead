const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const {parseHTML} = require('linkedom');
const {window} = parseHTML('<html><body></body></html>');
vm.runInNewContext(fs.readFileSync('custom_components/is_it_dead/frontend/is_it_dead_panel.js','utf8'), {HTMLElement:window.HTMLElement, customElements:window.customElements, document:window.document, console, setTimeout, clearTimeout, setInterval, clearInterval});
const make = () => new (window.customElements.get('is-it-dead-panel-v1-4-2'))();
const state = (id, status='alive') => ({entity_id:'binary_sensor.'+id, state:'off', attributes:{device_name:id, tracked_device_id:id, health_status:status, entity_count:1, entities:['sensor.'+id], entity_details:[{entity_id:'sensor.'+id,state:'20'}]}});
test('expanded entities preserve DOM identity across reports and sorting', () => {
 const p=make(); p.hass={states:{"binary_sensor.a":state('a'),"binary_sensor.b":state('b')}};
 p._expandedDevices.add('binary_sensor.a'); p.render();
 const card=p.shadowRoot.querySelector('[data-render-key="binary_sensor.a"]');
 assert.ok(card);
 const wrapper=card.querySelector('.entity-details-wrapper');
 assert.ok(wrapper);
 for(let i=0;i<5;i++) p.hass={states:{"binary_sensor.a":state('a'),"binary_sensor.b":state('b','dead')}};
 assert.equal(p.shadowRoot.querySelector('[data-render-key="binary_sensor.a"]'),card);
 assert.equal(card.querySelector('.entity-details-wrapper'),wrapper);
 assert.match(wrapper.getAttribute('style'),/max-height: none/);
 p._expandedDevices.delete('binary_sensor.a'); p.render();
 assert.match(wrapper.getAttribute('style'),/max-height: 0/);
});

const click = el => el.dispatchEvent(new window.Event('click', {bubbles:true}));
test('missing health counts, sorts and filters as insufficient evidence', () => {
 const p=make(), b=state('b');
 delete b.attributes.health_status;
 b.state='on';
 p.hass={states:{'binary_sensor.a':state('a'),'binary_sensor.b':b}};
 const root=p.shadowRoot;
 assert.equal(root.querySelector('#stat-learning').textContent,'1');
 assert.equal(root.querySelector('#stat-healthy').textContent,'1');
 assert.ok(root.querySelector('.device-card .health-badge').classList.contains('learning'));
 click(root.querySelector('[data-filter="alive"]'));
 assert.equal(root.querySelector('[data-render-key="binary_sensor.b"]'),null);
 click(root.querySelector('[data-filter="learning"]'));
 assert.ok(root.querySelector('[data-render-key="binary_sensor.b"]'));
});

test('only explicit entity evidence marks rows active or silent, including legacy lists', () => {
 const p=make(), a=state('a');
 const entities=['sensor.active','sensor.silent','sensor.unclassified'];
 Object.assign(a.attributes,{entities,entity_count:3,active_entities:[entities[0]],silent_entities:[entities[1]]});
 for(const details of [entities.map(entity_id=>({entity_id,last_reported:null})),undefined]) {
  a.attributes.entity_details=details;
  p.hass={states:{'binary_sensor.a':a}};
  const icons=p.shadowRoot.querySelectorAll('.entity-status-icon');
  assert.deepEqual(Array.from(icons,icon=>icon.title),['Active','Silent — no recent reports','Activity unknown']);
  assert.equal(icons[2].textContent,'?');
 }
});

test('real expand clicks stay open through repeated hass updates and close once', () => {
 const p=make(); const data={states:{'binary_sensor.a':state('a')}};p.hass=data;
 click(p.shadowRoot.querySelector('.expand-toggle span'));
 const wrapper=p.shadowRoot.querySelector('.entity-details-wrapper');
 for(let i=0;i<20;i++){p.hass=data;assert.match(wrapper.getAttribute('style'),/none/);}
 click(p.shadowRoot.querySelector('.expand-toggle span'));
 for(let i=0;i<10;i++){p.hass=data;assert.match(wrapper.getAttribute('style'),/max-height: 0/);}
 assert.equal(p.shadowRoot.querySelector('.entity-details-wrapper'),wrapper);
});
test('guided review needs explicit start, preserves disabled automations and renders progress', async () => {
 const p=make();const calls=[];
 const preview={devices:[{device_id:'a',name:'Door',native_radio:true,needs_wake:true}],automations:[{entity_id:'automation.one',name:'Light',related:true,state:'on'},{entity_id:'automation.two',name:'Already off',related:true,state:'off'}],session:{}};
 p.hass={states:{'binary_sensor.a':state('a')},callWS:async req=>{calls.push(req);return {response:req.service==='test_preview'?preview:{active:true,phase:'active',expires_at:Date.now()/1000+1800,restore:['automation.one'],devices:{a:{device_id:'a',name:'Door',status:'observed',evidence:'radio'}}}};}};
 await p._openTest();
 assert.deepEqual(calls.map(c=>c.service),['test_preview']);
 await p._testAction({target:p.shadowRoot.querySelector('[data-test-action="review"]')});
 assert.equal(p.shadowRoot.querySelector('[data-test-automation="automation.two"]').disabled,true);
 await p._testAction({target:p.shadowRoot.querySelector('[data-test-action="start"]')});
 assert.deepEqual(Array.from(calls.at(-1).service_data.automation_ids),['automation.one']);
 assert.match(p.shadowRoot.querySelector('#guided-test').textContent,/Contact radio reçu/);
 const row=p.shadowRoot.querySelector('[data-render-key="test:a"]');assert.ok(row.classList.contains('test-done'));p._renderTest();
 assert.equal(p.shadowRoot.querySelector('[data-render-key="test:a"]'),row);
 await p._testAction({target:p.shadowRoot.querySelector('[data-test-action="close"]')});
 assert.equal(calls.some(c=>c.service==='end_test'),false);
 p.disconnectedCallback();
});
test('Zigbee probe button and generic test button reflect backend capability',()=>{
 const p=make();const a=state('a');a.attributes.zigbee_evidence={backend:'zha'};
 p.hass={states:{'binary_sensor.a':a,'binary_sensor.b':state('b')}};
 assert.ok(p.shadowRoot.querySelector('[data-render-key="binary_sensor.a"] [data-action="check"]'));
 assert.equal(p.shadowRoot.querySelector('[data-render-key="binary_sensor.b"] [data-action="check"]'),null);
 assert.equal(p.shadowRoot.querySelectorAll('[data-action="manual-test"]').length,2);
});

test('Zigbee checks show the previous result, timestamp and cooldown without claiming a new reply', async () => {
 const p=make(), a=state('a');
 const evidence=a.attributes.zigbee_evidence={backend:'zha'};
 const calls=[];
 p.hass={states:{'binary_sensor.a':a},callService:async (...args)=>{calls.push(args);}};
 const card=p.shadowRoot.querySelector('.device-card');
 assert.match(card.textContent,/No check recorded/);
 for(const checked_at of [undefined,Date.now()/1000-600,Date.now()/1000-10]) {
  evidence.last_probe={status:'radio_reply',checked_at};
  p.render();
  const time=checked_at ? new Date(checked_at*1000).toLocaleString() : 'Time unknown';
  assert.ok(card.textContent.includes('Last check · radio reply · '+time));
  assert.match(card.textContent,/five-minute cooldown/);
 }
 const previous=card.textContent;
 click(card.querySelector('[data-action="check"]'));
 await Promise.resolve();
 assert.equal(calls[0][1],'check_device');
 p.render();
 assert.equal(card.textContent,previous);
});

test('HA cached panel names all mount and receive properties before attachment', () => {
 for(const name of ['is-it-dead-panel','is-it-dead-panel-v1-3-0','is-it-dead-panel-v1-3-1','is-it-dead-panel-v1-3-2','is-it-dead-panel-v1-3-3','is-it-dead-panel-v1-4-0','is-it-dead-panel-v1-4-1','is-it-dead-panel-v1-4-2']) {
  const p=window.document.createElement(name);
  // Match Home Assistant: create by config.name, set props, then append.
  Object.assign(p,{panel:{config:{_panel_custom:{name}}},hass:{states:{'binary_sensor.a':state('a')}},narrow:false,route:{path:''}});
  window.document.body.appendChild(p);
  assert.match(p.shadowRoot.querySelector('h1').textContent,/1\.4\.2/);
  assert.equal(p.shadowRoot.querySelectorAll('.device-card').length,1);
  p.remove();
 }
});
test('loading the module via another URL does not re-register existing elements', () => {
 const source=fs.readFileSync('custom_components/is_it_dead/frontend/is_it_dead_panel.js','utf8');
 assert.doesNotThrow(()=>vm.runInNewContext(source,{HTMLElement:window.HTMLElement,customElements:window.customElements,document:window.document,console,setTimeout,clearTimeout,setInterval,clearInterval}));
});


test('automation review shows indirect reasons and all unmatched automations without disclosure', () => {
 const p=make();p.hass={states:{}};p._testOpen=true;p._testStage='review';p._testSelected=new Set(['a']);p._testAutomations=new Set(['automation.leak']);
 p._testPreview={automations:[{entity_id:'automation.leak',name:'Leak alert',state:'on',related:true,reasons:['Lien possible : template dynamique']},{entity_id:'automation.extra',name:'Other protection',state:'on',related:false,needs_review:true}]};
 p._renderTest();const host=p.shadowRoot.querySelector('#guided-test');
 assert.match(host.textContent,/template dynamique/);
 assert.match(host.textContent,/Other protection/);
 assert.equal(host.querySelector('[data-test-automation="automation.extra"]').closest('details'),null);
});


test('battery editor escapes notes and preserves draft during state updates', () => {
 const p=make();const device=state('a');p.hass={states:{'binary_sensor.a':device}};
 const host=window.document.createElement('div');host.id='battery-editor';p.shadowRoot.appendChild(host);
 p._renderBatteryEditor(host,'a',{battery_type:'AAA',quantity:2,comment:'<img src=x onerror=alert(1)>',history:[{date:'2026-09-01',comment:'<script>bad</script>'}]});
 assert.equal(host.querySelector('img'),null);assert.equal(host.querySelector('script'),null);
 const note=host.querySelector('textarea');note.value='Piles lithium, brouillon';
 for(let i=0;i<5;i++)p.hass={states:{'binary_sensor.a':device}};
 assert.equal(host.querySelector('textarea'),note);assert.equal(note.value,'Piles lithium, brouillon');
 assert.ok(host.querySelector('#battery-replaced'));
});


test('saving a battery note does not log a replacement; replacement sends explicit date and id', async () => {
 const p=make();const calls=[];const profile={battery_type:'AAA',quantity:2,comment:'Lithium',history:[]};
 p.hass={states:{},callWS:async req=>{calls.push(req);return {response:profile};}};
 const host=window.document.createElement('div');p.shadowRoot.appendChild(host);
 p._renderBatteryEditor(host,'device-a',profile);
 let form=host.querySelector('form');form.reportValidity=()=>true;
 await form.onsubmit({preventDefault(){}});
 assert.equal(calls[0].service,'save_battery');assert.equal(calls[0].service_data.comment,'Lithium');
 assert.equal(calls[0].service_data.replacement_date,undefined);
 form=host.querySelector('form');form.reportValidity=()=>true;
 form.querySelector('[name="replacement_date"]').value='2026-09-01';
 await host.querySelector('#battery-replaced').onclick();
 assert.equal(calls[1].service_data.replacement_date,'2026-09-01');
 assert.ok(calls[1].service_data.request_id);
 assert.match(host.textContent,/Remplacement enregistré/);
});
