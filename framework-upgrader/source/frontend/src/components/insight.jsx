import React, { useState } from 'react';
import {
  Box, Button, Card, CardBody, CheckBox, DataTable, Layer, Notification, Spinner, Tag, Text,
} from 'grommet';
import {
  StatusCriticalSmall, StatusWarningSmall, StatusGoodSmall, StatusInfoSmall, Robot, Refresh, Pin,
} from 'grommet-icons';
import { api } from '../api.js';
import { SectionTitle } from './common.jsx';

export const LEVEL = {
  critical: { color: 'status-critical', Icon: StatusCriticalSmall, label: 'Critical' },
  fail: { color: 'status-critical', Icon: StatusCriticalSmall, label: 'Fail' },
  warning: { color: 'status-warning', Icon: StatusWarningSmall, label: 'Warning' },
  warn: { color: 'status-warning', Icon: StatusWarningSmall, label: 'Warning' },
  info: { color: 'blue', Icon: StatusInfoSmall, label: 'Info' },
  ok: { color: 'status-ok', Icon: StatusGoodSmall, label: 'OK' },
};

export function Checks({ items }) {
  return (
    <Box gap="xsmall">
      {(items || []).map((c, i) => {
        const L = LEVEL[c.status] || LEVEL.info;
        return (
          <Box key={`${c.label}-${i}`} direction="row" gap="small" align="start" pad={{ vertical: 'xxsmall' }}>
            <Box pad={{ top: '3px' }}><L.Icon color={L.color} size="small" /></Box>
            <Box flex>
              <Text size="small" weight={600}>{c.label}</Text>
              <Text size="xsmall" color="text-weak" wordBreak="break-word">{c.detail}</Text>
            </Box>
          </Box>
        );
      })}
    </Box>
  );
}

export function AiButton({ app, me, question, context, label = 'Explain with AI' }) {
  const [busy, setBusy] = useState(false);
  const [answer, setAnswer] = useState('');
  const [err, setErr] = useState('');
  if (!me?.features?.ai) return null;
  const run = async () => {
    setBusy(true); setErr(''); setAnswer('');
    try {
      setAnswer((await api.explain(app, question, context)).answer);
    } catch (e) {
      setErr(e.message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <Box gap="small">
      <Box direction="row"><Button icon={<Robot />} label={label} onClick={run} busy={busy} secondary /></Box>
      {err && <Notification status="critical" message={err} />}
      {answer && (
        <Box background="background-contrast" round="small" pad="medium" border={{ color: 'brand' }}>
          <Text size="xsmall" color="text-weak" margin={{ bottom: 'xsmall' }}>AI explanation – check before acting</Text>
          <Text size="small" style={{ whiteSpace: 'pre-wrap' }}>{answer}</Text>
        </Box>
      )}
    </Box>
  );
}

export function PreflightCard({ app, target }) {
  const [items, setItems] = useState(null);
  const [busy, setBusy] = useState(false);
  const load = async () => {
    if (!target) return;
    setBusy(true);
    try {
      setItems(await api.preflight(app, target));
    } catch (e) {
      setItems([{ status: 'fail', label: 'Pre-flight', detail: e.message }]);
    } finally {
      setBusy(false);
    }
  };
  React.useEffect(() => { setItems(null); load(); }, [app.ns, app.name, target]); // eslint-disable-line react-hooks/exhaustive-deps
  const fails = (items || []).filter((c) => c.status === 'fail').length;
  const warns = (items || []).filter((c) => c.status === 'warn').length;
  return (
    <Card background="background-front" elevation="small" round="small" flex={false} data-tour="preflight">
      <CardBody pad="medium" gap="small">
        <Box direction="row" justify="between" align="center">
          <SectionTitle title="Pre-flight checks" subtitle="Is the cluster and this app ready for the change?" />
          <Box direction="row" gap="small" align="center">
            {items && <Tag size="small" value={fails ? `${fails} blocking` : warns ? `${warns} to review` : 'all clear'} />}
            <Button icon={busy ? <Spinner size="xsmall" /> : <Refresh size="small" />} onClick={load} a11yTitle="Re-run" tip="Re-run" />
          </Box>
        </Box>
        {items ? <Checks items={items} /> : <Spinner />}
      </CardBody>
    </Card>
  );
}

export function RisksCard({ app, me, analysis, loading }) {
  const [tab, setTab] = useState('risks');
  if (!analysis && !loading) return null;
  const a = analysis || {};
  const flags = a.flags || [];
  const crit = flags.filter((f) => f.level === 'critical').length;
  const warn = flags.filter((f) => f.level === 'warning').length;
  const d = a.diff || {};
  return (
    <Card background="background-front" elevation="small" round="small" flex={false} data-tour="risks">
      <CardBody pad="medium" gap="medium">
        <Box direction="row" justify="between" align="center">
          <SectionTitle title="Risks & changes"
            subtitle="Both chart versions rendered with helm template and compared – what will really change in Kubernetes" />
          {loading ? <Spinner size="small" /> : (
            <Box direction="row" gap="xsmall">
              <Tag size="small" value={`${crit} critical`} />
              <Tag size="small" value={`${warn} warnings`} />
            </Box>
          )}
        </Box>
        {a.available === false && <Notification status="warning" message={`Manifest analysis unavailable: ${a.reason}`} />}
        {a.available && (
          <>
            <Box direction="row" gap="small" wrap>
              {[['risks', `Risks (${flags.length})`], ['images', `Images (${(a.images || []).length})`],
                ['changes', `Resources (${(d.changed || []).length} changed · ${(d.added || []).length} new · ${(d.removed || []).length} removed)`],
                ['capacity', 'Capacity']].map(([k, l]) => (
                <Button key={k} label={l} size="small" primary={tab === k} secondary={tab !== k} onClick={() => setTab(k)} />
              ))}
            </Box>
            {a.promotion && (
              <Notification status={a.promotion.match ? 'normal' : 'warning'} title="Imported plan check"
                message={a.promotion.match ? 'Rendered images match the plan exported from the other cluster.'
                  : `Different from the exported plan. Missing: ${a.promotion.missing.join(', ') || '–'} · Extra: ${a.promotion.extra.join(', ') || '–'}`} />
            )}
            {tab === 'risks' && (
              <Box gap="xsmall">
                {!flags.length && <Notification status="normal" message="No risks found in the rendered manifests." />}
                {flags.map((f, i) => {
                  const L = LEVEL[f.level] || LEVEL.info;
                  return (
                    <Box key={`${f.kind}-${i}`} direction="row" gap="small" pad="small" round="xsmall"
                      background={f.level === 'critical' ? { color: 'status-critical', opacity: 'weak' } : f.level === 'warning' ? { color: 'status-warning', opacity: 'weak' } : undefined}>
                      <Box pad={{ top: '3px' }}><L.Icon color={L.color} size="small" /></Box>
                      <Box flex>
                        <Text size="small" weight={600}>{f.title}</Text>
                        <Text size="xsmall" wordBreak="break-all">{f.detail}</Text>
                      </Box>
                    </Box>
                  );
                })}
                {!!flags.length && (
                  <AiButton app={app} me={me} label="Explain these risks"
                    question="Explain these upgrade risks for this application and what I should do before applying."
                    context={{ flags, images: a.images, removed: d.removed, immutable: d.immutable }} />
                )}
              </Box>
            )}
            {tab === 'images' && (
              <DataTable data={a.images || []} primaryKey={false} pad="xsmall" columns={[
                { property: 'workload', header: 'Workload', render: (r) => <Text size="small">{r.workload} · {r.container}</Text> },
                { property: 'old', header: 'Now', render: (r) => <Text size="xsmall" wordBreak="break-all">{r.old || '–'}</Text> },
                { property: 'new', header: 'After', render: (r) => <Text size="xsmall" weight={600} wordBreak="break-all">{r.new || '(removed)'}</Text> },
              ]} />
            )}
            {tab === 'changes' && (
              <Box gap="small">
                {!!(d.pvcDeleted || []).length && <Notification status="critical" title="PVCs would be deleted" message={(d.pvcDeleted || []).map((p) => p.name).join(', ')} />}
                <DataTable pad="xsmall" primaryKey={false}
                  data={[...(d.removed || []).map((r) => ({ ...r, change: 'removed' })), ...(d.added || []).map((r) => ({ ...r, change: 'new' })),
                    ...(d.changed || []).map((r) => ({ ...r, change: r.rolls ? 'changed · pods restart' : 'changed' }))]}
                  columns={[
                    { property: 'change', header: 'Change', render: (r) => <Tag size="xsmall" value={r.change} /> },
                    { property: 'kind', header: 'Kind', render: (r) => <Text size="small">{r.kind}</Text> },
                    { property: 'name', header: 'Name', render: (r) => <Text size="small">{r.name}</Text> },
                    { property: 'notes', header: 'Notes', render: (r) => <Text size="xsmall" color="status-critical">{(r.notes || []).join('; ')}{r.keep ? 'kept (resource-policy: keep)' : ''}</Text> },
                  ]} />
                {!!(d.crds || []).length && <Text size="small">CRDs in chart: {d.crds.join(', ')}</Text>}
              </Box>
            )}
            {tab === 'capacity' && a.requests && (
              <Box gap="xsmall">
                <Text size="small">Resource requests of the release (all replicas):</Text>
                <DataTable pad="xsmall" primaryKey={false} data={['cpu', 'memoryGi', 'gpu'].map((k) => ({
                  k, old: a.requests.old[k], new: a.requests.new[k], delta: Math.round((a.requests.new[k] - a.requests.old[k]) * 100) / 100,
                }))} columns={[
                  { property: 'k', header: 'Resource' }, { property: 'old', header: 'Now' }, { property: 'new', header: 'After' },
                  { property: 'delta', header: 'Change', render: (r) => <Text weight={600} color={r.delta > 0 ? 'status-warning' : undefined}>{r.delta > 0 ? `+${r.delta}` : r.delta}</Text> },
                ]} />
                <Text size="xsmall" color="text-weak">Compare the increase with the free capacity in Pre-flight. Rolling updates briefly need old + new pods.</Text>
              </Box>
            )}
          </>
        )}
      </CardBody>
    </Card>
  );
}

export function PinsDialog({ app, onClose, onApply }) {
  const [items, setItems] = useState(null);
  const [sel, setSel] = useState([]);
  const [err, setErr] = useState('');
  React.useEffect(() => {
    api.pins(app).then((p) => { setItems(p); setSel(p.filter((x) => x.database).map((x) => x.path)); })
      .catch((e) => setErr(e.message));
  }, [app]);
  return (
    <Layer modal onEsc={onClose} onClickOutside={onClose}>
      <Box pad="medium" gap="medium" width="large">
        <Box direction="row" gap="small" align="center"><Pin /><Text size="large" weight="bold">Pin what is running</Text></Box>
        <Text size="small">Each row pins a value block to the exact image (registry, repository, tag and digest) that the pods run right now.
          Database images are selected by default – their major version must never change as a side effect of a chart.</Text>
        {err && <Notification status="critical" message={err} />}
        {!items && !err && <Spinner />}
        {items && !items.length && <Notification status="info" message="No image blocks in the values match the running images." />}
        {items && !!items.length && (
          <DataTable primaryKey="path" pad="xsmall" data={items} columns={[
            { property: 'sel', header: '', render: (r) => <CheckBox checked={sel.includes(r.path)} onChange={(e) => setSel((s) => (e.target.checked ? [...s, r.path] : s.filter((x) => x !== r.path)))} /> },
            { property: 'path', header: 'Values block', render: (r) => <Box><Text size="small" weight={600}>{r.path || '(root)'}</Text>{r.database && <Tag size="xsmall" value="database" />}</Box> },
            { property: 'image', header: 'Running image', render: (r) => <Text size="xsmall" wordBreak="break-all">{r.image}</Text> },
            { property: 'set', header: 'Will set', render: (r) => <Text size="xsmall" wordBreak="break-all" style={{ fontFamily: 'Menlo, monospace', whiteSpace: 'pre-wrap' }}>{Object.entries(r.set).map(([k, v]) => `${k}: ${v}`).join('\n')}</Text> },
          ]} />
        )}
        <Box direction="row" justify="end" gap="small">
          <Button label="Cancel" onClick={onClose} />
          <Button primary label={`Add ${sel.length} pin(s) to the plan`} disabled={!sel.length}
            onClick={() => onApply((items || []).filter((x) => sel.includes(x.path)))} />
        </Box>
      </Box>
    </Layer>
  );
}
