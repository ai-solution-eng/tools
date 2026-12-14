import React, { useCallback, useEffect, useState } from 'react';
import { Box, Button, Card, CardBody, CheckBox, DataTable, Layer, Notification, Text } from 'grommet';
import { StopFill, Checkmark } from 'grommet-icons';
import { api } from '../api.js';
import { CodeBlock, SectionTitle, StateBadge, fmtTime } from './common.jsx';
import { AiButton, Checks } from './insight.jsx';
import LiveNamespace from './LiveNamespace.jsx';

export default function StatusTab({ app, detail, me, onRefresh, toast }) {
  const F = me?.features || {};
  const [pods, setPods] = useState([]);
  const [pod, setPod] = useState(null);
  const [log, setLog] = useState('');
  const [auto, setAuto] = useState(true);
  const [err, setErr] = useState('');
  const [verifyRes, setVerifyRes] = useState(null);
  const [verifying, setVerifying] = useState(false);
  const [confirmStop, setConfirmStop] = useState(false);
  const [stopping, setStopping] = useState(false);

  const load = useCallback(async () => {
    try {
      const p = await api.jobs(app);
      setPods(p);
      const sel = pod && p.find((x) => x.name === pod) ? pod : p[0]?.name;
      setPod(sel || null);
      if (sel) setLog((await api.log(sel)).log);
      setErr('');
    } catch (e) {
      setErr(e.message);
    }
  }, [app, pod]);

  useEffect(() => { setPod(null); setLog(''); setVerifyRes(detail.lastOp?.verify || null); }, [app.ns, app.name]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => { load(); }, [app.ns, app.name, pod]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    if (!auto) return undefined;
    const t = setInterval(() => { load(); onRefresh(); }, 4000);
    return () => clearInterval(t);
  }, [auto, load, onRefresh]);

  const verify = async () => {
    setVerifying(true);
    try { setVerifyRes(await api.verify(app)); } catch (e) { toast({ status: 'critical', title: 'Verify failed', message: e.message }); }
    setVerifying(false);
  };
  const stop = async () => {
    setStopping(true);
    try {
      const r = await api.stop(app);
      toast({ status: 'warning', title: 'Upgrade stopped', message: `Wanted set back to ${r.chartVersion}. Jobs ended: ${r.jobsEnded.join(', ') || 'none'}.` });
      onRefresh();
    } catch (e) {
      toast({ status: 'critical', title: 'Stop failed', message: e.message });
    }
    setStopping(false); setConfirmStop(false);
  };

  const pending = detail.running && detail.running !== detail.wanted;
  const busy = !['ready', 'warning', 'error'].includes(detail.state);
  const rows = [
    { field: 'chartVersion', spec: detail.wanted, status: detail.running },
    { field: 'state', spec: '', status: <StateBadge state={detail.state} /> },
    { field: 'healthState', spec: '', status: detail.status?.healthState },
    { field: 'generation', spec: String(detail.generation ?? ''), status: String(detail.status?.generation ?? '') },
    { field: 'last run', spec: '', status: String(detail.status?.retryTimestamp ?? '') },
  ];
  const fr = detail.status?.failureReason;
  const last = detail.lastOp;

  return (
    <Box gap="medium" pad={{ vertical: 'medium' }} flex={false} data-tour="status-tab">
      {err && <Notification status="critical" message={err} />}

      <Card background="background-front" elevation="small" round="small" flex={false} data-tour="stop-verify">
        <CardBody pad="medium" gap="small">
          <Box direction="row" justify="between" align="center" wrap gap="small">
            <SectionTitle title="Run control" subtitle={last ? `Last: ${last.kind} ${last.from} → ${last.to} by ${last.user} · ${last.state}` : 'No run recorded by this tool yet'} />
            <Box direction="row" gap="small">
              <Button icon={<Checkmark />} label="Verify now" onClick={verify} busy={verifying} secondary />
              <Button icon={<StopFill />} label="Stop upgrade" color="status-critical" primary={pending || busy}
                disabled={!me?.canWrite || !(pending || busy)} onClick={() => setConfirmStop(true)}
                tip="Set wanted back to the running version, then end the running helm Job" />
            </Box>
          </Box>
          {verifyRes && (
            <Box gap="xsmall">
              <Text size="small" weight={600}>Verification: {verifyRes.overall?.toUpperCase()} · {fmtTime(verifyRes.time)}</Text>
              <Checks items={verifyRes.checks} />
            </Box>
          )}
        </CardBody>
      </Card>

      {F.appInsight && <LiveNamespace app={app} live={auto} />}

      <Box direction="row-responsive" gap="medium">
        <Card background="background-front" elevation="small" round="small" flex basis="1/2">
          <CardBody pad="medium">
            <SectionTitle title="Wanted vs running" subtitle="App config spec vs status" />
            <DataTable data={rows} primaryKey="field" pad="xsmall" columns={[
              { property: 'field', header: 'Field', render: (d) => <Text size="small" color="text-weak">{d.field}</Text> },
              { property: 'spec', header: 'Wanted (spec)', render: (d) => <Text size="small" weight={500}>{d.spec}</Text> },
              { property: 'status', header: 'Running (status)', render: (d) => (typeof d.status === 'string' ? <Text size="small" weight={500}>{d.status}</Text> : d.status) },
            ]} />
          </CardBody>
        </Card>
        <Card background="background-front" elevation="small" round="small" flex basis="1/2">
          <CardBody pad="medium" gap="small">
            <SectionTitle title="Last failure" subtitle="status.failureReason – kept after the Job is gone" />
            {fr ? <CodeBlock height="220px" wrap>{String(fr).slice(-15000)}</CodeBlock> : <Notification status="normal" message="No failure recorded." />}
            {(fr || pending) && (
              <AiButton app={app} me={me} label="Explain this failure"
                question="Why did this upgrade fail or hang, is data at risk, and what exactly should I do now?" />
            )}
          </CardBody>
        </Card>
      </Box>

      <Card background="background-front" elevation="small" round="small" flex={false}>
        <CardBody pad="medium" gap="small">
          <Box direction="row" justify="between" align="center">
            <SectionTitle title="Helm run log" subtitle="Operator Job pods (kept about 1 hour). Empty until helm finishes – watch the live namespace above." />
            <CheckBox toggle checked={auto} onChange={(e) => setAuto(e.target.checked)} label={<Text size="small">Live</Text>} />
          </Box>
          {pods.length ? (
            <Box direction="row-responsive" gap="medium">
              <Box width={{ min: '300px' }} gap="xsmall">
                {pods.map((p) => (
                  <Box key={p.name} pad="small" round="xsmall" onClick={() => setPod(p.name)}
                    background={p.name === pod ? 'background-contrast' : undefined}
                    border={{ color: p.name === pod ? 'brand' : 'border-weak' }} style={{ cursor: 'pointer' }}>
                    <Text size="xsmall" weight={600} wordBreak="break-all">{p.name}</Text>
                    <Text size="xsmall" color="text-weak">{p.phase} · {fmtTime(p.created)}</Text>
                  </Box>
                ))}
              </Box>
              <Box flex><CodeBlock dark wrap height="360px">{log}</CodeBlock></Box>
            </Box>
          ) : <Text size="small" color="text-weak">No recent helm Jobs for this framework.</Text>}
        </CardBody>
      </Card>

      {confirmStop && (
        <Layer modal onEsc={() => setConfirmStop(false)} onClickOutside={() => setConfirmStop(false)}>
          <Box pad="medium" gap="medium" width="medium">
            <Box direction="row" gap="small" align="center"><StopFill color="status-critical" /><Text size="large" weight="bold">Stop the upgrade?</Text></Box>
            <Text size="small">1. Wanted version goes back to <b>{detail.running}</b> (values unchanged), so the operator stops retrying.<br />
              2. {F.stop ? 'The running helm Job is ended.' : 'The running helm Job finishes its current attempt (Job deletion is disabled).'}<br />
              A backup of the current config is saved first. Database migrations already made are not reverted.</Text>
            <Box direction="row" justify="end" gap="small">
              <Button label="Cancel" onClick={() => setConfirmStop(false)} />
              <Button primary color="status-critical" label="Stop upgrade" onClick={stop} busy={stopping} />
            </Box>
          </Box>
        </Layer>
      )}
    </Box>
  );
}
