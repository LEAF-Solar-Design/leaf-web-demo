import { describe, it, expect } from 'vitest';
import { ACI_RGB, aciToHex, polylineDrawColor, partitionByDrawColor } from './entityColor.js';
import { entityToPolyline } from '../cadedit/engineIntake.js';

describe('entityColor', () => {
  it('ACI_RGB matches requirements', () => {
    expect(ACI_RGB.length).toBe(256);
    expect(Object.isFrozen(ACI_RGB)).toBe(true);
    expect(aciToHex(1)).toBe(0xFF0000);
    expect(aciToHex(2)).toBe(0xFFFF00);
    expect(aciToHex(3)).toBe(0x00FF00);
    expect(aciToHex(7)).toBe(0xFFFFFF);
    expect(aciToHex(10)).toBe(0xFF0000);
    expect(aciToHex(255)).toBe(0xFFFFFF);
    expect(aciToHex(0)).toBe(null);
    expect(aciToHex(256)).toBe(null);
    expect(aciToHex(1.5)).toBe(null);
    expect(aciToHex('1')).toBe(null);
  });

  it('polylineDrawColor matches requirements', () => {
    expect(polylineDrawColor({handle:'A', color:[255,220,0]}, null)).toBe(0xFFDC00);
    expect(polylineDrawColor({handle:'A', color:1}, null)).toBe(0xFF0000);
    expect(polylineDrawColor({handle:'A'}, {A:{aci:3, rgb:null}})).toBe(0x00FF00);
    expect(polylineDrawColor({handle:'A', sourceHandle:'B'}, {B:{aci:256, rgb:[1,2,3]}})).toBe(0x010203);
    expect(polylineDrawColor({handle:'A'}, {A:{aci:256, rgb:null}})).toBe(null);
    expect(polylineDrawColor({handle:'A'}, null)).toBe(null);
    expect(polylineDrawColor({handle:'A', color:[300,0,0]}, null)).toBe(null);
    expect(polylineDrawColor({handle:'A', color:[0,0,0]}, null)).toBe(0);
  });

  it('partitionByDrawColor matches requirements', () => {
    const polys = [
      {handle:'a'},
      {handle:'b', color:1},
      {handle:'c'},
      {handle:'d', color:1}
    ];
    const map = partitionByDrawColor(polys, null);
    expect(map.size).toBe(2);
    expect(map.get(null)).toEqual([polys[0], polys[2]]);
    expect(map.get(0xFF0000)).toEqual([polys[1], polys[3]]);
    expect(partitionByDrawColor([{handle:'k', color:[0,0,0]}], null).has(0)).toBe(true);
  });

  it('entityToPolyline updates', () => {
    const pl1 = {id:'1F', type:'LWPOLYLINE', layer:'LOTS', vertices:[[0,0],[1,0],[1,1]], closed:true, aci:1};
    const res1 = entityToPolyline(pl1, 1);
    expect(res1.color).toBe(1);

    const pl2 = {id:'2F', type:'LWPOLYLINE', layer:'LOTS', vertices:[[0,0],[1,0],[1,1]], closed:true, trueColor:[255,220,0]};
    const res2 = entityToPolyline(pl2, 1);
    expect(res2.color).toEqual([255,220,0]);

    const pl3 = {id:'3F', type:'LWPOLYLINE', layer:'LOTS', vertices:[[0,0],[1,0],[1,1]], closed:true, aci:256};
    const res3 = entityToPolyline(pl3, 1);
    expect('color' in res3).toBe(false);
  });
});

describe('recolorLayerGroups (G7)', () => {
  it('skips fixed-colour children', async () => {
    const { recolorLayerGroups } = await import('./Viewer.jsx')
    let layerSets = 0
    let fixedSets = 0
    const group = { children: [
      { material: { color: { set() { layerSets++ } } }, userData: {} },
      { material: { color: { set() { fixedSets++ } } }, userData: { fixedColor: true } },
    ] }
    expect(recolorLayerGroups(new Map([['LOTS', group]]), () => '#123456')).toBe(1)
    expect(layerSets).toBe(1)
    expect(fixedSets).toBe(0)
  })
})
