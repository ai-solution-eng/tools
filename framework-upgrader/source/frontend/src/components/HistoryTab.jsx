import React, { useEffect, useState } from 'react';
import { Box, Button, Card, CardBody, DataTable, Layer, Notification, Text } from 'grommet';
import { Revert, StopFill } from 'grommet-icons';
import { api } from '../api.js';
import { CodeBlock, SectionTitle, fmtTime } from './common.jsx';
import { Checks } from './insight.jsx';

export default function HistoryTab({ app, detail, me, onApplied, toast }) {
  const [items, setItems] = useState([]);
  const [sel, setSel] = useState(null);
  const [confirm, setConfirm] = useState(null); // {kind:'restore'|'stop'}
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const [runs, setRuns] = useState([]);
  const [dumps, setDumps] = useState(null);
  const [auditItems, setAuditItems] = useState([]);
  const [runSel, setRunSel] = useState(null);

  const load = async () => {
    api.ops(app.name).then(setRuns).catch(() => setRuns([]));
    api.dumps(app).then(setDumps).catch(() => setDumps(null));
    api.audit(app.name).then(setAuditItems).catch(() => setAuditItems([]));
    try {
      const b = await api.backups(app);
      setItems(b);
      setSel((s) => (s && b.find((x) => x.id === s.id)) || b[0] || null);
      setErr('');
    } catch (e) {
      setErr(e.message);
    }
  };
  useEffect(() => { setSel(null); load(); }, [app.ns, app.name]); // eslint-disable-line react-hooks/exhaustive-deps

  const run = async () => {
    setBusy(true);
    try {
      const r = await api.restore(app, confirm.kind === 'restore' ? sel.id : null);
      toast({ status: 'normal', title: 'Restore started', message: `${app.label} → ${r.chartVersion}. Follow it in Status & logs.` });
      setConfirm(null);
      onApplied();
      load();
    } catch (e) {
      toast({ status: 'critical', title: 'Restore failed', message: e.message });
      setConfirm(null);
    } finally {
      setBusy(false);
    }
  };

  const pending = detail.running && detail.running !== detail.wanted;

  return (
    <Box gap="medium" pad={{ vertical: 'medium' }} flex={false} data-tour="history-tab">
      {err && <Notification status="critical" message={err} />}
      {pending && (
        <Notification
          status="warning"
          title={`Wanted ${detail.wanted}, running ${detail.running}`}
          message="An upgrade is pending or failed. Stop it by setting the version back to the running one (current values are kept), or restore a backup."
          actions={me?.canWrite ? [{ label: `Set back to ${detail.running}`, onClick: () => setConfirm({ kind: 'stop' }) }] : undefined}
        />
      )}
      <Box direction="row-responsive" gap="medium">
        <Card background="background-front" elevation="small" round="small" flex basis="1/2">
          <CardBody pad="medium" gap="small">
            <SectionTitle title="Backups" subtitle="Saved before every change made with this tool (last 10)" />
            {items.length ? (
              <DataTable
                data={items}
                primaryKey="id"
                pad="xsmall"
                onClickRow={({ datum }) => setSel(datum)}
                rowProps={sel ? { [sel.id]: { background: 'background-contrast' } } : undefined}
                columns={[
                  { property: 'timestamp', header: 'When', render: (d) => <Text size="small">{fmtTime(d.timestamp)}</Text> },
                  { property: 'chartVersion', header: 'Version', render: (d) => <Text size="small" weight={600}>{d.chartVersion}</Text> },
                  { property: 'note', header: 'Note', render: (d) => <Text size="small" color="text-weak">{d.note}</Text> },
                  { property: 'user', header: 'By', render: (d) => <Text size="small" color="text-weak" truncate>{d.user}</Text> },
                ]}
              />
            ) : <Text size="small" color="text-weak">No backups yet. One is created automatically before your first change.</Text>}
          </CardBody>
        </Card>
        <Card background="background-front" elevation="small" round="small" flex basis="1/2">
          <CardBody pad="medium" gap="small">
            <Box direction="row" justify="between" align="center">
              <SectionTitle title="Backup contents" subtitle={sel ? `${sel.chartVersion} · ${fmtTime(sel.timestamp)}` : 'Select a backup'} />
              {sel && (
                <Button primary icon={<Revert />} label={`Restore ${sel.chartVersion}`} disabled={!me?.canWrite}
                  onClick={() => setConfirm({ kind: 'restore' })} />
              )}
            </Box>
            {sel && <CodeBlock height="420px">{sel.yaml}</CodeBlock>}
          </CardBody>
        </Card>
      </Box>


      <Card background="background-front" elevation="small" round="small" flex={false}>
        <CardBody pad="medium" gap="small">
          <SectionTitle title="Runs" subtitle="Every apply / restore / stop made with this tool, with the automatic verification" />
          {runs.length ? (
            <DataTable data={runs} primaryKey="id" pad="xsmall" onClickRow={({ datum }) => setRunSel(datum)} columns={[
              { property: 'startedAt', header: 'Started', render: (r) => <Text size="small">{fmtTime(r.startedAt)}</Text> },
              { property: 'kind', header: 'Action', render: (r) => <Text size="small">{r.kind}</Text> },
              { property: 'to', header: 'Versions', render: (r) => <Text size="small" weight={600}>{r.from} → {r.to}</Text> },
              { property: 'state', header: 'Result', render: (r) => <Text size="small" weight={600}
                color={r.state === 'succeeded' ? 'status-ok' : ['failed', 'verify-failed'].includes(r.state) ? 'status-critical' : r.state === 'running' ? 'blue' : 'status-warning'}>{r.state}</Text> },
              { property: 'user', header: 'By', render: (r) => <Text size="small" color="text-weak" truncate>{r.user}</Text> },
            ]} />
          ) : <Text size="small" color="text-weak">No runs yet.</Text>}
          {runSel && (
            <Box gap="xsmall" pad="small" background="background-contrast" round="small">
              <Text size="small" weight={600}>{runSel.kind} {runSel.from} → {runSel.to} · {runSel.state}</Text>
              {runSel.note && <Text size="xsmall">{runSel.note}</Text>}
              {runSel.verify && <Checks items={runSel.verify.checks} />}
              {runSel.failure && <CodeBlock wrap height="160px">{runSel.failure}</CodeBlock>}
              {!!(runSel.dumps || []).length && <Text size="xsmall">Dumps: {runSel.dumps.map((d) => `${d.pod} ${d.ok ? 'ok' : d.error}`).join(', ')}</Text>}
            </Box>
          )}
        </CardBody>
      </Card>

      {dumps && (dumps.enabled || (dumps.files || []).length > 0) && (
        <Card background="background-front" elevation="small" round="small" flex={false}>
          <CardBody pad="medium" gap="small">
            <SectionTitle title="Database dumps" subtitle={`Taken before upgrades. Databases found: ${(dumps.targets || []).map((t) => `${t.pod} (${t.kind})`).join(', ') || 'none'}`} />
            {(dumps.files || []).length ? (dumps.files || []).map((f) => (
              <Box key={f.file} direction="row" justify="between" pad={{ vertical: 'xxsmall' }} border={{ side: 'bottom', color: 'border-weak' }}>
                <Text size="small">{f.file}</Text>
                <Box direction="row" gap="small" align="center">
                  <Text size="xsmall" color="text-weak">{Math.round(f.bytes / 1024)} KiB</Text>
                  {me?.canWrite && <a href={`/api/dumps/${f.file}`} download><Text size="small" color="brand">Download</Text></a>}
                </Box>
              </Box>
            )) : <Text size="small" color="text-weak">No dumps yet. Tick "Dump the app's databases" when applying.</Text>}
          </CardBody>
        </Card>
      )}

      <Card background="background-front" elevation="small" round="small" flex={false}>
        <CardBody pad="medium" gap="small">
          <SectionTitle title="Audit trail" subtitle="Who did what to this framework" />
          {auditItems.length ? (
            <DataTable data={auditItems.slice(0, 50)} primaryKey={false} pad="xsmall" columns={[
              { property: 'time', header: 'When', render: (r) => <Text size="small">{fmtTime(r.time)}</Text> },
              { property: 'user', header: 'Who', render: (r) => <Text size="small" truncate>{r.user}</Text> },
              { property: 'action', header: 'Action', render: (r) => <Text size="small" weight={600}>{r.action}</Text> },
              { property: 'detail', header: 'Detail', render: (r) => <Text size="xsmall" color="text-weak" wordBreak="break-word">{r.detail}</Text> },
            ]} />
          ) : <Text size="small" color="text-weak">Nothing recorded yet.</Text>}
        </CardBody>
      </Card>

      {confirm && (
        <Layer modal onEsc={() => setConfirm(null)} onClickOutside={() => setConfirm(null)}>
          <Box pad="medium" gap="medium" width="medium">
            <Box direction="row" gap="small" align="center">
              {confirm.kind === 'restore' ? <Revert /> : <StopFill />}
              <Text size="large" weight="bold">{confirm.kind === 'restore' ? 'Restore backup?' : 'Stop the pending upgrade?'}</Text>
            </Box>
            <Text size="small">
              {confirm.kind === 'restore'
                ? `${app.label} will be set to ${sel?.chartVersion} with the values from ${fmtTime(sel?.timestamp)}, in one helm run.`
                : `spec.chartVersion goes back to ${detail.running}; values stay as they are.`}
              {' '}A backup of the current state is saved first. App data and database migrations are not reverted.
            </Text>
            <Box direction="row" justify="end" gap="small">
              <Button label="Cancel" onClick={() => setConfirm(null)} />
              <Button primary label={confirm.kind === 'restore' ? 'Restore' : 'Stop upgrade'} onClick={run} busy={busy} />
            </Box>
          </Box>
        </Layer>
      )}
    </Box>
  );
}
