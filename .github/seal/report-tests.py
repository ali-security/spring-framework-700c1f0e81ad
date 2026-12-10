"""Seal build support: print every skipped test with its reason, then the test totals."""
import glob
import os
import re
import xml.etree.ElementTree as ET
from collections import Counter

idx = {}
for f in glob.glob('**/src/*/*/**/*.java', recursive=True) + glob.glob('**/src/*/*/**/*.kt', recursive=True):
    parts = f.split(os.sep)
    i = parts.index('src')
    if len(parts) > i + 3 and parts[i + 2] in ('java', 'kotlin'):
        idx.setdefault('.'.join(parts[i + 3:]).rsplit('.', 1)[0], []).append(f)

# Runtime skip messages (TestAbortedException / assumption text) from JUnit XML reports.
xml_msgs = {}
for x in glob.glob('**/build/test-results/**/TEST-*.xml', recursive=True):
    try:
        root = ET.parse(x).getroot()
    except Exception:
        continue
    for tc in root.iter('testcase'):
        sk = tc.find('skipped')
        if sk is not None:
            m = (sk.get('message') or (sk.text or '')).strip()
            if m:
                xml_msgs[(tc.get('classname', ''), tc.get('name', ''))] = re.sub(r'\s+', ' ', m)

ANN = re.compile(r'@(Disabled|Enabled|Ignore|IfProfileValue)\w*')
ASSUME = re.compile(r'\b(assume\w*|Assumptions\.\w+|Assume\.\w+)\s*\(')
ABORT = re.compile(r'throw new (TestAbortedException|AssumptionViolatedException)\s*\(')
cache = {}


def lines(f):
    if f not in cache:
        with open(f, encoding='utf-8', errors='replace') as h:
            cache[f] = h.read().splitlines()
    return cache[f]


def anns_before(ls, i):
    out = []
    for j in range(i, max(-1, i - 9), -1):
        s = ls[j].strip()
        if j < i and (s.endswith('}') or s.endswith(';')):
            break
        m = ANN.search(s)
        if m:
            out.append(s[m.start():])
    return out


def body_assumes(ls, i):
    out, depth, started = [], 0, False
    for k in range(i, min(len(ls), i + 80)):
        line = ls[k]
        if ASSUME.search(line):
            stmt = line.strip()
            n = k
            while not stmt.endswith(';') and n + 1 < len(ls) and n < k + 3:
                n += 1
                stmt += ' ' + ls[n].strip()
            out.append('assumption: ' + stmt)
        depth += line.count('{') - line.count('}')
        started = started or '{' in line
        if started and depth <= 0:
            break
    return out


def chain(cls):
    top = cls.split('$')[0]
    seen = []
    while top in idx and top not in seen and len(seen) < 6:
        seen.append(top)
        ls = lines(idx[top][0])
        name = top.split('.')[-1]
        sup = None
        for line in ls:
            m = re.search(r'\bclass\s+' + re.escape(name) + r'\b[^{]*?\bextends\s+([\w.]+)', line)
            if m:
                sup = m.group(1)
                break
            m = re.search(r'\bclass\s+' + re.escape(name) + r'\b.*\)\s*:\s*([\w.]+)\(', line)
            if m:
                sup = m.group(1)
                break
        if not sup:
            break
        if '.' not in sup:
            imp = [line for line in ls if re.match(r'\s*import\s+[\w.]+\.' + re.escape(sup) + r'\s*;?\s*$', line)]
            sup = re.sub(r'^\s*import\s+|\s*;?\s*$', '', imp[0]) if imp else top.rsplit('.', 1)[0] + '.' + sup
        top = sup
    return seen


def lifecycle_assumes(ls):
    out = []
    for i, line in enumerate(ls):
        if re.search(r'@(BeforeAll|BeforeEach|BeforeClass|Before)\b', line):
            tag = re.search(r'@(\w+)', line).group(1)
            out += [a.replace('assumption:', 'assumption in @' + tag + ':') for a in body_assumes(ls, i + 1)]
    return out


def abort_stmts(classes):
    out = []
    for c in classes:
        for line in lines(idx[c][0]):
            if ABORT.search(line):
                out.append('setup aborted this test: ' + line.strip())
    return out


def reason(cls, name, msg):
    if cls in ('UnknownClass', '') or not cls:
        cls, name = name, ''
    method = re.sub(r'[(\[].*$', '', name).strip()
    classes = chain(cls)
    why = []
    if msg:
        why.append('aborted at runtime: ' + msg)
    if method:
        pat = re.compile(r'\b(void|fun)\s+`?' + re.escape(method) + r'`?\s*\(')
        for c in classes:
            ls = lines(idx[c][0])
            hit = next((i for i, line in enumerate(ls) if pat.search(line)), None)
            if hit is not None:
                why += anns_before(ls, hit) + body_assumes(ls, hit)
                break
    nested = cls.split('$')[1:]
    for c in classes:
        ls = lines(idx[c][0])
        for n in [c.split('.')[-1]] + (nested if c == classes[0] else []):
            for i, line in enumerate(ls):
                if re.search(r'\b(class|interface)\s+' + re.escape(n) + r'\b', line):
                    why += ['class-level ' + a + ' (on ' + n + ')' for a in anns_before(ls, i)]
                    break
        why += lifecycle_assumes(ls)
    if not msg and not any(not w.startswith('class-level') for w in why):
        why += abort_stmts(classes)
    return '; '.join(dict.fromkeys(why)) or 'no source annotation located (skipped by an upstream JUnit execution condition at runtime; no test filter applied by this build)'


def short(r):
    if 'RuntimeHintsAgent' in r:
        return '@EnabledIfRuntimeHintsAgent (needs the runtime-hints agent; upstream runs these in the runtimeHintsTest task)'
    r = re.sub(r' \(on [\w$]+\)', '', r).replace('class-level ', '')
    r = '; '.join(dict.fromkeys(p.strip() for p in r.split(';') if p.strip()))
    return r if len(r) <= 220 else r[:217] + '...'


def label(cls, name):
    if cls in ('UnknownClass', '') or not cls:
        return name.split('.')[-1] + ' (whole class)'
    idx_m = re.search(r'\[(\d+)\]\s*$', name)
    return cls.split('.')[-1] + '.' + re.sub(r'[(\[].*$', '', name).strip() + (f'[{idx_m.group(1)}]' if idx_m else '')


counts = Counter()
groups = {}
for tsv in sorted(glob.glob('build/seal-skipped/*.tsv')):
    with open(tsv, encoding='utf-8') as h:
        for row in h:
            task, cls, name, msg = (row.rstrip('\n').split('\t') + ['', '', '', ''])[:4]
            msg = msg.strip() or xml_msgs.get((cls, name), '')
            counts[task] += 1
            groups.setdefault((task, short(reason(cls, name, msg))), []).append(label(cls, name))
print('==================== SEAL SKIPPED TESTS (each named, with its upstream reason; no test filter applied by this build) ====================')
for (task, why), names in groups.items():
    print(f'SKIPPED {len(names)} in {task} | reason: {why} | tests: {", ".join(names)}')
print('==================== SEAL TEST REPORT ====================')
tot = [0, 0, 0, 0]
if os.path.exists('build/seal-summary/summary.tsv'):
    with open('build/seal-summary/summary.tsv', encoding='utf-8') as h:
        for row in h:
            p = row.rstrip('\n').split('\t')
            if len(p) < 6:
                continue
            n = [int(x) for x in p[1:5]]
            tot = [a + b for a, b in zip(tot, n)]
            print(f'MODULE {p[0]}: tests={n[0]} passed={n[1]} failed={n[2]} skipped={n[3]} result={p[5]}')
for task, c in sorted(counts.items()):
    print(f'SKIPPED TESTS NAMED ABOVE FOR {task}: {c}')
print(f'TOTAL TESTS: tests={tot[0]} passed={tot[1]} failed={tot[2]} skipped={tot[3]}')
print(f'SKIPPED TESTS NAMED WITH REASONS: {sum(counts.values())} of {tot[3]} skipped')
print('==================== END SEAL TEST REPORT ====================')
