import React, { useEffect, useState } from 'react';
import { Box, Button, Card, CardBody, DataTable, Notification, Spinner, Tag, Text } from 'grommet';
import { Refresh, Checkmark, Close } from 'grommet-icons';
import { api } from '../api.js';
import { AppAvatar, SectionTitle, StateBadge, fmtTime } from './common.jsx';

export function FleetView({ onOpen }) {
  const [rows, setRows] = useState(null);
  const [err, setErr] = useState('');
  const load = (refresh) => api.fleet(refresh).then(setRows).catch((e) => setErr(e.message));
  useEffect(() => { load(false); }, []);
  const updates = (rows || []).filter((r) => r.updateAvailable).length;
  const risky = (rows || []).filter((r) => r.risks.length).length;
  const pinned = (rows || []).reduce((n, r) => n + r.pinnedCopies, 0);
  return (
    <Box gap="medium" pad={{ vertical: 'medium' }} flex={false} data-tour="fleet">
      <Box direction="row" justify="between" align="center">
        <SectionTitle title="Fleet" subtitle="Every framework at a glance – what needs attention this week" />
        <Button icon={<Refresh />} label="Refresh" onClick={() => { setRows(null); load(true); }} secondary />
      </Box>
      {err && <Notification status="critical" message={err} />}
      {!rows && !err && <Spinner />}
      {rows && (
        <>
          <Box direction="row" gap="medium" wrap>
            {[['Frameworks', rows.length], ['Updates available', updates], ['With upgrade risks', risky], ['Pinned copies of defaults', pinned]].map(([l, v]) => (
              <Card key={l} background="background-front" elevation="small" round="small" pad="medium" width="220px">
                <Text size="xsmall" color="text-weak" style={{ textTransform: 'uppercase', letterSpacing: '0.06em' }}>{l}</Text>
                <Text size="xxlarge" weight="bold">{v}</Text>
              </Card>
            ))}
          </Box>
          <Card background="background-front" elevation="small" round="small" flex={false}>
            <CardBody pad="small">
              <DataTable data={rows} primaryKey={false} pad="small" onClickRow={({ datum }) => onOpen(datum)} columns={[
                { property: 'label', header: 'Framework', render: (r) => (
                  <Box direction="row" gap="small" align="center"><AppAvatar app={r} size="28px" />
                    <Box><Text size="small" weight={600}>{r.label}</Text><Text size="xsmall" color="text-weak">{r.chart}</Text></Box></Box>) },
                { property: 'running', header: 'Running', render: (r) => <Text size="small">{r.running || '–'}{r.wanted !== r.running ? ` → ${r.wanted}` : ''}</Text> },
                { property: 'newest', header: 'Newest', render: (r) => (r.updateAvailable ? <Tag size="small" value={`${r.newest} available`} /> : <Text size="small" color="text-weak">{r.newest || '–'}</Text>) },
                { property: 'state', header: 'State', render: (r) => <StateBadge state={r.state} /> },
                { property: 'pinnedCopies', header: 'Pinned copies', render: (r) => <Text size="small" color={r.pinnedCopies > 10 ? 'status-warning' : undefined}>{r.pinnedCopies}</Text> },
                { property: 'risks', header: 'Risks', render: (r) => <Box direction="row" gap="xxsmall" wrap>{r.risks.map((x) => <Tag key={x} size="xsmall" value={x} />)}</Box> },
                { property: 'lastOp', header: 'Last change', render: (r) => (r.lastOp ? <Text size="xsmall">{r.lastOp.kind} {r.lastOp.from}→{r.lastOp.to} · {r.lastOp.state}<br />{fmtTime(r.lastOp.startedAt)}</Text> : <Text size="xsmall" color="text-weak">–</Text>) },
              ]} />
            </CardBody>
          </Card>
          <Text size="xsmall" color="text-weak">"Pinned copies" = stored values identical to chart defaults. They freeze those defaults on a plain Upgrade – store Minimal values to clear them.</Text>
        </>
      )}
    </Box>
  );
}

export function ApprovalsView({ me, toast, onChange }) {
  const [rows, setRows] = useState(null);
  const load = () => api.requests().then(setRows).catch(() => setRows([]));
  useEffect(() => { load(); }, []);
  const decide = async (id, d) => {
    try { await api.decide(id, d); toast({ status: 'normal', title: d === 'approve' ? 'Approved' : 'Rejected', message: `Request ${id}` }); load(); onChange?.(); }
    catch (e) { toast({ status: 'critical', title: 'Failed', message: e.message }); }
  };
  return (
    <Box gap="medium" pad={{ vertical: 'medium' }} flex={false} data-tour="approvals">
      <SectionTitle title="Approvals & schedule" subtitle={`Approval required for: ${me?.features?.approvals || 'none'}. Requesters cannot approve their own changes.`} />
      {!rows && <Spinner />}
      {rows && !rows.length && <Notification status="info" message="No requests. Changes that need approval, or that you schedule, appear here." />}
      {rows && !!rows.length && (
        <Card background="background-front" elevation="small" round="small" flex={false}>
          <CardBody pad="small">
            <DataTable data={rows} primaryKey="id" pad="small" columns={[
              { property: 'createdAt', header: 'Requested', render: (r) => <Text size="small">{fmtTime(r.createdAt)}<br /><Text size="xsmall" color="text-weak">{r.requester}</Text></Text> },
              { property: 'app', header: 'Framework', render: (r) => <Text size="small" weight={600}>{r.app.label}</Text> },
              { property: 'target', header: 'Change', render: (r) => <Text size="small">{r.from} → {r.target}{r.risky ? ' · risky' : ''}{r.dump ? ' · dump' : ''}</Text> },
              { property: 'scheduleAt', header: 'When', render: (r) => <Text size="small">{r.scheduleAt ? fmtTime(r.scheduleAt) : 'on approval'}</Text> },
              { property: 'state', header: 'State', render: (r) => <Tag size="small" value={r.state + (r.approver ? ` by ${r.approver}` : '')} /> },
              { property: 'note', header: 'Note', render: (r) => <Text size="xsmall" color="text-weak">{r.note || r.error || ''}</Text> },
              { property: 'act', header: '', render: (r) => (r.state === 'pending' && me?.isApprover && me?.canWrite ? (
                <Box direction="row" gap="xsmall">
                  <Button size="small" primary icon={<Checkmark size="small" />} label="Approve" onClick={() => decide(r.id, 'approve')} />
                  <Button size="small" icon={<Close size="small" />} label="Reject" onClick={() => decide(r.id, 'reject')} />
                </Box>) : null) },
            ]} />
          </CardBody>
        </Card>
      )}
    </Box>
  );
}

export function ActivityView() {
  const [rows, setRows] = useState(null);
  useEffect(() => { api.audit('').then(setRows).catch(() => setRows([])); }, []);
  return (
    <Box gap="medium" pad={{ vertical: 'medium' }} flex={false}>
      <SectionTitle title="Activity" subtitle="Audit trail across all frameworks (last 300 entries)" />
      {!rows && <Spinner />}
      {rows && (
        <Card background="background-front" elevation="small" round="small" flex={false}>
          <CardBody pad="small">
            <DataTable data={rows} primaryKey={false} pad="xsmall" paginate={{ step: 30 }} columns={[
              { property: 'time', header: 'When', render: (r) => <Text size="small">{fmtTime(r.time)}</Text> },
              { property: 'app', header: 'Framework', render: (r) => <Text size="small" weight={600}>{typeof r.app === 'string' ? r.app : r.app?.label}</Text> },
              { property: 'action', header: 'Action', render: (r) => <Tag size="xsmall" value={r.action} /> },
              { property: 'user', header: 'Who', render: (r) => <Text size="small" truncate>{r.user}</Text> },
              { property: 'detail', header: 'Detail', render: (r) => <Text size="xsmall" color="text-weak" wordBreak="break-word">{r.detail}</Text> },
            ]} />
          </CardBody>
        </Card>
      )}
    </Box>
  );
}
