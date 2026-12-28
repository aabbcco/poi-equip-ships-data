#!/usr/bin/env node
/**
 * get_kaisou_materials.js - Generate kaisou_materials.json for poi-plugin-leveling-plan
 *
 * Data sources:
 *   1. api_start2.json (from https://raw.githubusercontent.com/Tibowl/api_start2/master/start2.json):
 *      - remodel graph: api_aftershipid / api_afterlv edges (incl. reversible cycles)
 *      - ammo/steel costs: api_afterbull / api_afterfuel
 *      - api_mst_shipupgrade: blueprint/catapult/report/aviation/arms/tech
 *   2. Official game client main.js (https://w01y.kancolle-server.com/kcs2/js/main.js):
 *      - Dynamically deobfuscated and executed in Node vm (variable-name- and
 *        hex-offset-agnostic): ShipUpgradeModel, ShipUpgradeModelHolder,
 *        KaizoValidateModel key->id map, and convertSlotItem dummy->slotitem map.
 *      - Authoritative for devkit/buildkit/hokoheso/boiler/revkit/arsenal and
 *        all equipment remodel requirements (incl. minimum improvement stars).
 *
 * Output schema (one entry per remodel edge, keyed by the pre-remodel form id):
 *   "<cur_ship_id>": {
 *     "ammo": int,
 *     "steel": int,
 *     "consumable": [[useitem_id, count], ...],
 *     "equipment":  [[equip_id, count, stars?], ...]  // stars optional;
 *                   // stars=10 means star-max, stars=N means star N or above
 *   }
 *
 * Legacy dual-emit (transition period): old plugin releases (<=0.4.0) cannot
 * read the `equipment` field, so every boiler equipment row (87) is mirrored
 * into `consumable` under the legacy pseudo-useitem id 899. The new plugin
 * parser maps 899 back to equipment 87 and drops it whenever the real
 * equipment row is present, so neither side double-counts. Retire this together
 * with the plugin-side LEGACY_CONSUMABLE_ALIASES once adoption is high enough.
 *
 * Usage: node scripts/get_kaisou_materials.js <api_start2.json> <main.js> <output.json>
 */
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const BOILER_EQUIP_ID = 87;  // 新型高温高圧缶 is slotitem 87, NOT a useitem
const LEGACY_BOILER_ID = 899; // 旧插件兼容的虚构 useitem id（过渡期双发，勿扩大使用范围）

// Canonical consumable ordering matching existing production output
const CONSUMABLE_ORDER = [58, 65, 78, 3, 2, 75, 77, 94, 100, 104, 4];
const CONSUMABLE_ORDER_INDEX = new Map(CONSUMABLE_ORDER.map((id, i) => [id, i]));

const DUMMY_EQUIP_IDS = new Set([701, 702, 703, 704, 705, 706, 707, 708, 709]);

function extractBalanced(src, openIdx, openCh, closeCh) {
  let depth = 0;
  let inStr = null;
  let esc = false;
  for (let i = openIdx; i < src.length; i++) {
    const ch = src[i];
    if (inStr) {
      if (esc) {
        esc = false;
        continue;
      }
      if (ch === '\\') {
        esc = true;
        continue;
      }
      if (ch === inStr) inStr = null;
      continue;
    }
    if (ch === '"' || ch === "'" || ch === '`') {
      inStr = ch;
      continue;
    }
    if (ch === openCh) {
      depth++;
    } else if (ch === closeCh) {
      depth--;
      if (depth === 0) return src.slice(openIdx, i + 1);
    }
  }
  throw new Error(`Unbalanced ${openCh}${closeCh} starting at index ${openIdx}`);
}

function extractFunctionDecl(src, fnName) {
  const re = new RegExp(`\\bfunction\\s+${fnName}\\s*\\(`);
  const m = src.match(re);
  if (!m) {
    throw new Error(`Failed to locate function ${fnName} in main.js`);
  }
  const parenOpen = m.index + m[0].length - 1;
  const params = extractBalanced(src, parenOpen, '(', ')');
  const braceStart = src.indexOf('{', parenOpen + params.length);
  const body = extractBalanced(src, braceStart, '{', '}');
  const end = braceStart + body.length;
  return { start: m.index, end, text: src.slice(m.index, end) };
}

function deobfuscateMainJs(mainCode) {
  // Locate the string-array rotator IIFE anywhere in the file (obfuscator shuffles top-level block order)
  const rotRe = /\(function\s*\(\s*(_0x[0-9a-f]+)\s*,\s*(_0x[0-9a-f]+)\s*\)\s*\{/g;
  let rotMatch = null;
  let fnStart = -1;
  let rotBody = '';
  let callOpen = -1;
  let callArgs = '';
  let arrName = '';
  let decName = '';

  while ((rotMatch = rotRe.exec(mainCode)) !== null) {
    const candidateFnStart = rotMatch.index + 1;
    const braceStart = rotMatch.index + rotMatch[0].length - 1;
    let candidateBody;
    try {
      candidateBody = extractBalanced(mainCode, braceStart, '{', '}');
    } catch (_) {
      continue;
    }
    if (!candidateBody.includes('parseInt(') || !candidateBody.includes('while(')) {
      continue;
    }
    const candidateCallOpen = mainCode.indexOf('(', braceStart + candidateBody.length);
    if (candidateCallOpen < 0) continue;
    let candidateCallArgs;
    try {
      candidateCallArgs = extractBalanced(mainCode, candidateCallOpen, '(', ')');
    } catch (_) {
      continue;
    }
    const arrMatch = candidateCallArgs.match(/^\(\s*(_0x[0-9a-f]+)\s*,/);
    if (!arrMatch) continue;
    const parseCallMatch = candidateBody.match(/parseInt\s*\(\s*(_0x[0-9a-f]+)\s*\(/);
    if (!parseCallMatch) continue;

    const calledFn = parseCallMatch[1];
    const aliasMatch = candidateBody.match(new RegExp(`\\b${calledFn}\\s*=\\s*(_0x[0-9a-f]+)\\b`));
    fnStart = candidateFnStart;
    rotBody = candidateBody;
    callOpen = candidateCallOpen;
    callArgs = candidateCallArgs;
    arrName = arrMatch[1];
    decName = aliasMatch ? aliasMatch[1] : calledFn;
    break;
  }

  if (!rotMatch) {
    throw new Error('Failed to locate string-array rotator IIFE in main.js');
  }

  const rotatorText = '(' + mainCode.slice(fnStart, callOpen + callArgs.length) + ');';
  const decDecl = extractFunctionDecl(mainCode, decName);
  const arrDecl = extractFunctionDecl(mainCode, arrName);

  const decSandbox = {};
  vm.runInNewContext(`${decDecl.text}\n${arrDecl.text}\n${rotatorText}\nthis.decode = ${decName};`, decSandbox);

  // Strip the 3 obfuscator wrapper spans from mainCode before decoding body strings
  const spans = [
    { start: rotMatch.index, end: callOpen + callArgs.length },
    { start: decDecl.start, end: decDecl.end },
    { start: arrDecl.start, end: arrDecl.end },
  ].sort((a, b) => b.start - a.start);
  let body = mainCode;
  for (const sp of spans) {
    body = body.slice(0, sp.start) + body.slice(sp.end);
  }

  const aliasSet = new Set([decName]);
  let changed = true;
  while (changed) {
    changed = false;
    for (const m of body.matchAll(/\b(_0x[0-9a-f]+)\s*=\s*(_0x[0-9a-f]+)\b/g)) {
      if (aliasSet.has(m[2]) && !aliasSet.has(m[1])) {
        aliasSet.add(m[1]);
        changed = true;
      }
    }
  }

  const decoded = body.replace(/\b(_0x[0-9a-f]+)\((0x[0-9a-f]+)\)/g, (full, fn, hex) => {
    if (!aliasSet.has(fn)) return full;
    try {
      const val = decSandbox.decode(parseInt(hex, 16));
      if (typeof val === 'string') return JSON.stringify(val);
    } catch (_) {}
    return full;
  });

  return { decName, decode: decSandbox.decode, decoded };
}

function extractMaterials(api, mainCode) {
  const data = api.api_data || api;
  const { decName, decode, decoded } = deobfuscateMainJs(mainCode);

  // 1. ShipUpgradeModel class body
  const mUpModel = decoded.match(/\["ShipUpgradeModel"\]=class\s*\{/);
  if (!mUpModel) {
    throw new Error('Failed to locate ShipUpgradeModel class in main.js');
  }
  const upModelClassBody = extractBalanced(decoded, mUpModel.index + mUpModel[0].length - 1, '{', '}');
  const objUtilVarMatch = upModelClassBody.match(/([a-zA-Z0-9_$]+)\["ObjUtil"\]\["getNumber"\]/);
  const objUtilVar = objUtilVarMatch ? objUtilVarMatch[1] : '_objUtil';

  // 2. ShipUpgradeModelHolder class body
  const mHolderExport = decoded.match(/\["ShipUpgradeModelHolder"\]=void\s+(?:0x0|0)\b/);
  if (!mHolderExport) {
    throw new Error('Failed to locate ShipUpgradeModelHolder export in main.js');
  }
  const idxHolderExport = mHolderExport.index;
  const mHolderClass = decoded.slice(idxHolderExport).match(/class\s+([a-zA-Z0-9_$]+)\s*\{/);
  if (!mHolderClass) {
    throw new Error('Failed to locate ShipUpgradeModelHolder class in main.js');
  }
  const holderClassBody = extractBalanced(
    decoded,
    idxHolderExport + mHolderClass.index + mHolderClass[0].length - 1,
    '{',
    '}'
  );

  // 3. KaizoValidateModel key -> item ID map
  const idxKaizoVal = decoded.indexOf('["KaizoValidateModel"]');
  if (idxKaizoVal < 0) {
    throw new Error('Failed to locate KaizoValidateModel in main.js');
  }
  const kaizoChunk = decoded.slice(Math.max(0, idxKaizoVal - 2000), idxKaizoVal + 3000);
  const mKeyMap = kaizoChunk.match(/\{[^{}]*['"]ammo['"]\s*:\s*(?:0x20|32)\b/);
  if (!mKeyMap) {
    throw new Error('Failed to locate KaizoValidateModel key->id map in main.js');
  }
  const keyMapSrc = extractBalanced(kaizoChunk, mKeyMap.index, '{', '}');
  const keyToId = vm.runInNewContext(`(${keyMapSrc})`);

  // 4. convertSlotItem dummy ID -> { mst_id, level } map
  const idxConvert = decoded.indexOf('["getDummy2SlotIdKeys"]=');
  if (idxConvert < 0) {
    throw new Error('Failed to locate getDummy2SlotIdKeys in main.js');
  }
  const convChunk = decoded.slice(idxConvert, idxConvert + 3000);
  const mDummyMap = convChunk.match(/new\s+Map\s*\(\s*\[\s*\[\s*(?:0x2bd|701)\b/);
  if (!mDummyMap) {
    throw new Error('Failed to locate dummy->slotitem Map in main.js');
  }
  const dummyMapOpenParen = convChunk.indexOf('(', mDummyMap.index);
  const dummyMapSrc = 'new Map' + extractBalanced(convChunk, dummyMapOpenParen, '(', ')');
  const dummyToSlot = vm.runInNewContext(dummyMapSrc);

  // 5. Instantiate ShipUpgradeModel and ShipUpgradeModelHolder in sandbox
  const shipsById = new Map();
  for (const s of data.api_mst_ship || []) {
    if (s.api_id < 1500) {
      shipsById.set(s.api_id, {
        remodeling_level: Number(s.api_afterlv) || 0,
        remodeled_mst_id: Number(s.api_aftershipid) || 0,
        remodeling_ammo: Number(s.api_afterbull) || 0,
        remodeling_steel: Number(s.api_afterfuel) || 0,
      });
    }
  }

  const evalSandbox = {
    [decName]: decode,
    [objUtilVar]: {
      ObjUtil: {
        getNumber: (o, k) => (o && o[k] != null ? Number(o[k]) || 0 : 0),
      },
    },
  };

  for (const m of (upModelClassBody + '\n' + holderClassBody).matchAll(/=\s*(_0x[0-9a-f]+)\b/g)) {
    if (!(m[1] in evalSandbox)) evalSandbox[m[1]] = () => '';
  }

  vm.runInNewContext(
    `
    const ShipUpgradeModel = class ${upModelClassBody};
    const ShipUpgradeModelHolder = class ${holderClassBody};
    this.ShipUpgradeModel = ShipUpgradeModel;
    this.ShipUpgradeModelHolder = ShipUpgradeModelHolder;
    `,
    evalSandbox
  );

  const holder = new evalSandbox.ShipUpgradeModelHolder();
  holder._getMst = (id) => shipsById.get(id) || null;
  holder._dic = {};
  for (const item of data.api_mst_shipupgrade || []) {
    const m = new evalSandbox.ShipUpgradeModel(item);
    // Match ShipUpgradeModelHolderEdit.setData: keep first entry per mst_id_before
    if (m.mst_id_before > 0 && holder._dic[m.mst_id_before] == null) {
      holder._dic[m.mst_id_before] = m;
    }
  }

  const output = {};
  const sortedShipIds = Array.from(shipsById.keys()).sort((a, b) => a - b);
  for (const cid of sortedShipIds) {
    const s = shipsById.get(cid);
    if (s.remodeled_mst_id <= 0) continue;

    const req = holder.getRequires(cid);
    const consumable = [];
    const equipment = [];

    for (const [k, rawCount] of Object.entries(req)) {
      const count = Number(rawCount) || 0;
      if (count <= 0) continue;
      if (!(k in keyToId)) {
        throw new Error(`Unknown require key "${k}" (count=${count}) for ship ${cid}`);
      }
      const itemId = keyToId[k];
      if (itemId === 32 || itemId === 33) continue; // ammo, steel are top-level fields
      if (dummyToSlot.has(itemId)) {
        const slot = dummyToSlot.get(itemId);
        equipment.push(slot.level > 0 ? [slot.mst_id, count, slot.level] : [slot.mst_id, count]);
      } else {
        consumable.push([itemId, count]);
      }
    }

    consumable.sort((a, b) => {
      const ia = CONSUMABLE_ORDER_INDEX.has(a[0]) ? CONSUMABLE_ORDER_INDEX.get(a[0]) : CONSUMABLE_ORDER.length;
      const ib = CONSUMABLE_ORDER_INDEX.has(b[0]) ? CONSUMABLE_ORDER_INDEX.get(b[0]) : CONSUMABLE_ORDER.length;
      return ia !== ib ? ia - ib : a[0] - b[0];
    });

    // Legacy dual-emit (transition period): mirror boiler equipment rows (87)
    // into consumable under pseudo-useitem id 899 for old plugins (<=0.4.0).
    const boilerCount = equipment
      .filter((r) => r[0] === BOILER_EQUIP_ID)
      .reduce((acc, r) => acc + r[1], 0);
    if (boilerCount > 0 && !consumable.some((c) => c[0] === LEGACY_BOILER_ID)) {
      consumable.push([LEGACY_BOILER_ID, boilerCount]);
    }

    output[String(cid)] = {
      ammo: Number(req.ammo) || 0,
      steel: Number(req.steel) || 0,
      consumable,
      equipment,
    };
  }

  return output;
}

function tupleSet(arr) {
  return new Set(arr.map((r) => r.join(',')));
}

function setsEqual(a, b) {
  if (a.size !== b.size) return false;
  for (const v of a) {
    if (!b.has(v)) return false;
  }
  return true;
}

function isSubset(sub, sup) {
  for (const v of sub) {
    if (!sup.has(v)) return false;
  }
  return true;
}

function runSanityChecks(output) {
  const errors = [];
  const checkExact = (sid, expCons, expEquip) => {
    if (!(sid in output)) {
      errors.push(`${sid} missing`);
      return;
    }
    const cSet = tupleSet(output[sid].consumable);
    const eSet = tupleSet(output[sid].equipment);
    if (!setsEqual(cSet, tupleSet(expCons))) {
      errors.push(`${sid} consumable mismatch: ${JSON.stringify(output[sid].consumable)}`);
    }
    if (!setsEqual(eSet, tupleSet(expEquip))) {
      errors.push(`${sid} equipment mismatch: ${JSON.stringify(output[sid].equipment)}`);
    }
  };

  // Existing assertions
  checkExact('158', [[3, 55], [2, 22], [104, 3]], [[129, 1, 10], [28, 1, 4]]);
  checkExact('264', [[3, 120], [2, 36], [104, 4]], [[129, 2, 10], [30, 1, 4]]);
  checkExact('488', [[3, 55], [2, 22], [104, 3]], [[129, 1, 10], [30, 1, 4]]);
  checkExact('649', [[3, 36], [2, 18], [104, 2]], [[129, 1, 10], [28, 1, 4]]);
  // (899, 2) is the legacy dual-emit mirror of the boiler equipment row (87, 2)
  checkExact('136', [[58, 3], [78, 1], [75, 3], [899, 2]], [[87, 2]]);

  if (!('202' in output) || !setsEqual(tupleSet(output['202'].consumable), tupleSet([[3, 20], [2, 5], [75, 1]]))) {
    errors.push(`202 (Shirayuki Kai -> Kai Ni) devkit data lost: ${JSON.stringify(output['202'])}`);
  }
  if (!('228' in output) || !isSubset(tupleSet([[58, 1], [94, 2]]), tupleSet(output['228'].consumable))) {
    errors.push(`228 (Yukikaze Kai -> Tangyang) api merge lost: ${JSON.stringify(output['228'])}`);
  }
  if (!('151' in output) || !isSubset(tupleSet([[58, 2], [78, 1], [94, 2]]), tupleSet(output['151'].consumable))) {
    errors.push(`151 (Haruna Kai Ni -> Kai Ni Otsu) api merge lost: ${JSON.stringify(output['151'])}`);
  }

  // 2026-12-18 remodel assertions
  checkExact('246', [[78, 1], [3, 27], [2, 27], [104, 1]], [[40, 3, 2]]);
  checkExact('322', [[78, 1], [3, 30], [2, 15], [94, 1], [104, 1]], []);
  checkExact('354', [[3, 32], [2, 16], [104, 2]], [[28, 1, 4], [266, 2, 4]]);
  checkExact('355', [[3, 32], [2, 16], [104, 2]], [[28, 1, 4], [27, 1, 8]]);
  checkExact('399', [[3, 20], [2, 20], [104, 2]], [[210, 2], [522, 1, 4]]);

  // Guards: legacy 899 only alongside real boiler equipment 87; no dummy 701..709 in consumable
  for (const [sid, entry] of Object.entries(output)) {
    const hasBoilerEquip = entry.equipment.some((r) => r[0] === BOILER_EQUIP_ID);
    for (const [uid] of entry.consumable) {
      if (uid === LEGACY_BOILER_ID && !hasBoilerEquip) {
        errors.push(`legacy boiler id 899 without equipment row in ${sid}`);
      }
      if (DUMMY_EQUIP_IDS.has(uid)) {
        errors.push(`dummy equipment id ${uid} leaked into consumable for ${sid}`);
      }
    }
  }

  const totalEntries = Object.keys(output).length;
  if (totalEntries < 568) {
    errors.push(`too few remodel entries (${totalEntries} < 568)`);
  }

  return errors;
}

function main() {
  const args = process.argv.slice(2);
  if (args.length < 3) {
    console.error('Usage: node scripts/get_kaisou_materials.js <api_start2.json> <main.js> <output.json>');
    process.exit(2);
  }
  const [apiPath, mainJsPath, outPath] = args;

  const api = JSON.parse(fs.readFileSync(apiPath, 'utf8'));
  const mainCode = fs.readFileSync(mainJsPath, 'utf8');

  const output = extractMaterials(api, mainCode);
  const errors = runSanityChecks(output);

  const outDir = path.dirname(path.resolve(outPath));
  if (!fs.existsSync(outDir)) {
    fs.mkdirSync(outDir, { recursive: true });
  }
  fs.writeFileSync(outPath, JSON.stringify(output), 'utf8');

  const total = Object.keys(output).length;
  const equipShips = Object.values(output).filter((v) => v.equipment.length > 0).length;
  console.log(`Entries: ${total} (${equipShips} require equipment)`);

  if (errors.length > 0) {
    console.error('SANITY CHECK FAILED:');
    for (const e of errors) console.error('  ERROR: ' + e);
    process.exit(1);
  }
  console.log('Sanity checks passed.');
}

main();
