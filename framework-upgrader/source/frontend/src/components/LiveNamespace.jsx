import React, { useCallback, useEffect, useState } from 'react';
import { Box, Button, Card, CardBody, CheckBox, DataTable, Notification, Tag, Text } from 'grommet';
import { api } from '../api.js';
import { CodeBlock, SectionTitle, fmtTime } from './common.jsx';
import { LEVEL } from './insight.jsx';

export default function LiveNamespace({ app, live }) {
  const [data, setData] = useState(null);
  const [err, setErr] = useState('');
  const [pod, setPod] = useState(null);
  const [previous, setPrevious] = useState(false);
  const [log, setLog] = useState('');

  const load = useCallback(async () => {
    try {
      const d = await api.namespace(app);
      setData(d);
      setErr('');
      const sel = pod && d.pods.find((p) => p.name === pod.name) ? pod
        : d.pods.find((p) => p.restarts > 0 || (p.phase !== 'Running' && p.phase !== 'Succeeded')) || null;
      if (sel) {
        setPod(sel);
        setLog((await api.podlog(app, sel.name, '', previous)).log);
      }
    } catch (e) {
      setErr(e.message);
    }
  }, [app, pod, previous]);

  useEffect(() => { setPod(null); setLog(''); setData(null); }, [app.ns, app.name]);
  useEffect(() => { load(); }, [app.ns, app.name, pod?.name, previous]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!live) return undefined;
    const t = setInterval(load, 5000);
    return () => clearInterval(t);
  }, [live, load]);

  if (err) return <Notification status="warning" title="Live namespace view" message={err} />;
  if (!data) return null;
  const warnings = (data.events || []).filter((e) => e.type === 'Warning');
  return (
    <Card background="background-front" elevation="small" round="small" flex={false} data-tour="live-ns">
      <CardBody pad="medium" gap="medium">
        <SectionTitle title={`Live: namespace ${data.namespace}`}
          subtitle="What the pods are doing right now – Helm itself prints nothing until it finishes" />
        <DataTable data={data.pods} primaryKey="name" pad="xsmall" onClickRow={({ datum }) => setPod(datum)}
          rowProps={pod ? { [pod.name]: { background: 'background-contrast' } } : undefined}
          columns={[
            { property: 'name', header: 'Pod', render: (p) => <Text size="small" weight={600}>{p.name}</Text> },
            { property: 'phase', header: 'Status', render: (p) => {
              const bad = p.reason && /BackOff|Err|Crash|Invalid|Fail/i.test(p.reason);
              const L = bad ? LEVEL.critical : p.phase === 'Running' && p.ready >= p.containers ? LEVEL.ok : LEVEL.warning;
              return <Box direction="row" gap="xsmall" align="center"><L.Icon color={L.color} size="small" /><Text size="small">{p.reason || p.phase}</Text></Box>;
            } },
            { property: 'ready', header: 'Ready', render: (p) => <Text size="small">{p.ready}/{p.containers}</Text> },
            { property: 'restarts', header: 'Restarts', render: (p) => <Text size="small" color={p.restarts ? 'status-critical' : undefined} weight={p.restarts ? 'bold' : 'normal'}>{p.restarts}{p.lastTermination ? ` (${p.lastTermination})` : ''}</Text> },
            { property: 'images', header: 'Image', render: (p) => <Text size="xsmall" color="text-weak" wordBreak="break-all">{(p.images || []).map((i) => i.image).join(', ')}</Text> },
          ]} />
        {pod && (
          <Box gap="xsmall">
            <Box direction="row" justify="between" align="center">
              <Text size="small" weight={600}>Log: {pod.name}</Text>
              <CheckBox toggle checked={previous} onChange={(e) => setPrevious(e.target.checked)} label={<Text size="small">Previous (crashed) container</Text>} />
            </Box>
            <CodeBlock dark wrap height="300px">{log}</CodeBlock>
          </Box>
        )}
        <Box gap="xsmall">
          <Box direction="row" gap="small" align="center">
            <Text size="small" weight={600}>Recent events</Text>
            {!!warnings.length && <Tag size="xsmall" value={`${warnings.length} warnings`} />}
          </Box>
          <Box height={{ max: '260px' }} overflow="auto">
            {(data.events || []).slice(0, 30).map((e, i) => (
              <Box key={i} direction="row" gap="small" pad={{ vertical: 'xxsmall' }} border={{ side: 'bottom', color: 'border-weak' }}>
                <Text size="xsmall" color="text-weak" style={{ minWidth: 150 }}>{fmtTime(e.time)}</Text>
                <Text size="xsmall" weight={600} color={e.type === 'Warning' ? 'status-warning' : undefined} style={{ minWidth: 110 }}>{e.reason}</Text>
                <Text size="xsmall" style={{ minWidth: 220 }}>{e.object}</Text>
                <Text size="xsmall" color="text-weak" wordBreak="break-word">{e.message}{e.count > 1 ? ` ×${e.count}` : ''}</Text>
              </Box>
            ))}
          </Box>
        </Box>
        {!!(data.pvcs || []).length && (
          <Text size="xsmall" color="text-weak">
            PVCs: {data.pvcs.map((v) => `${v.name} (${v.size || '?'}${v.keep ? ', kept on uninstall' : ''})`).join(' · ')}
          </Text>
        )}
      </CardBody>
    </Card>
  );
}
