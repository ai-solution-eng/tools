import React, { useEffect, useMemo, useRef, useState } from 'react';
import {
  Accordion, AccordionPanel, Box, Button, Card, CardBody, CheckBox, DataTable, FileInput, Layer,
  Notification, RadioButtonGroup, Select, Spinner, Tag, Text, TextArea, TextInput,
} from 'grommet';
import { FormUp, Upload, Alert, Pin, Download, Clock, DocumentUpload } from 'grommet-icons';
import { api } from '../api.js';
import { SectionTitle } from './common.jsx';
import { PinsDialog, PreflightCard, RisksCard } from './insight.jsx';
import { BeforeChecklist } from './Guide.jsx';

function download(name, obj) {
  const blob = new Blob([JSON.stringify(obj, null, 2)], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = name;
  a.click();
}

export default function UpgradeTab({ app, detail, me, onApplied, onQueued, onGuide, toast }) {
  const F = me?.features || {};
  const pb = detail.playbook || {};
  const [versions, setVersions] = useState([]);
  const [target, setTarget] = useState('');
  const [plan, setPlan] = useState(null);
  const [keep, setKeep] = useState(null);
  const [mode, setMode] = useState('full');
  const [pins, setPins] = useState([]);
  const [yaml, setYaml] = useState('');
  const [yamlEdited, setYamlEdited] = useState(false);
  const [err, setErr] = useState('');
  const [loading, setLoading] = useState(false);
  const [analysis, setAnalysis] = useState(null);
  const [analyzing, setAnalyzing] = useState(false);
  const [file, setFile] = useState(null);
  const [uploading, setUploading] = useState(false);
  const [timeout, setTimeoutV] = useState(detail.timeout || '45m');
  const [backoff, setBackoff] = useState(String(detail.backoffLimit ?? 3));
  const [confirmBackup, setConfirmBackup] = useState(false);
  const [force, setForce] = useState(false);
  const [dump, setDump] = useState(false);
  const [acceptImmutable, setAcceptImmutable] = useState(false);
  const [scheduleAt, setScheduleAt] = useState('');
  const [note, setNote] = useState('');
  const [showConfirm, setShowConfirm] = useState(false);
  const [showPins, setShowPins] = useState(false);
  const [applying, setApplying] = useState(false);
  const [promotion, setPromotion] = useState(null);
  const [prepull, setPrepull] = useState(null);
  const analyzeTimer = useRef(null);

  const busy = !['ready', 'warning', 'error'].includes(detail.state);
  const critical = (analysis?.flags || []).some((f) => f.level === 'critical');
  const risky = critical || plan?.direction === 'down' || (analysis?.flags || []).some((f) => ['major', 'chart-major', 'database'].includes(f.kind));
  const needsApproval = F.approvals === 'all' || (F.approvals === 'risky' && risky);

  const loadVersions = async () => {
    try {
      const v = await api.versions(app);
      setVersions(v);
      setTarget((t) => t || (v.length ? v[0].version : ''));
    } catch (e) {
      setErr(e.message);
    }
  };

  useEffect(() => {
    setVersions([]); setTarget(''); setPlan(null); setKeep(null); setErr(''); setYamlEdited(false); setPins([]);
    setAnalysis(null); setPromotion(null); setPrepull(null); setMode('full'); setScheduleAt(''); setNote('');
    setTimeoutV(pb.timeout || detail.timeout || '45m'); setBackoff(String(pb.attempts ?? detail.backoffLimit ?? 3));
    setConfirmBackup(false); setForce(false); setDump(!!(F.dbBackup && pb.backupRequired)); setAcceptImmutable(false);
    loadVersions();
  }, [app.ns, app.name]); // eslint-disable-line react-hooks/exhaustive-deps

  // plan
  useEffect(() => {
    if (!target) return undefined;
    let cancelled = false;
    (async () => {
      setLoading(true); setErr('');
      try {
        const p = await api.plan(app, { target, keep, mode, pins });
        if (cancelled) return;
        setPlan(p);
        if (keep === null) setKeep(p.site.filter((s) => s.keep).map((s) => s.key));
        if (!yamlEdited) setYaml(p.yaml);
      } catch (e) {
        if (!cancelled) setErr(e.message);
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [target, keep, mode, pins]); // eslint-disable-line react-hooks/exhaustive-deps

  // analysis (debounced on the final YAML)
  useEffect(() => {
    if (!target || !yaml) return undefined;
    clearTimeout(analyzeTimer.current);
    analyzeTimer.current = setTimeout(async () => {
      setAnalyzing(true);
      try {
        setAnalysis(await api.analyze(app, { target, yaml, expectedImages: promotion?.expectedImages }));
      } catch (e) {
        setAnalysis({ available: false, reason: e.message });
      } finally {
        setAnalyzing(false);
      }
    }, 600);
    return () => clearTimeout(analyzeTimer.current);
  }, [target, yaml, promotion]); // eslint-disable-line react-hooks/exhaustive-deps

  // pre-pull polling
  useEffect(() => {
    if (!prepull?.tag || prepull.done) return undefined;
    const t = setInterval(async () => {
      try {
        const st = await api.prepullStatus(app, prepull.tag);
        const done = st.length && st.every((s) => ['pulled', 'failed'].includes(s.state));
        setPrepull((p) => ({ ...p, status: st, done }));
      } catch { /* keep polling */ }
    }, 3000);
    return () => clearInterval(t);
  }, [prepull?.tag, prepull?.done]); // eslint-disable-line react-hooks/exhaustive-deps

  const toggleKeep = (key, on) => {
    setYamlEdited(false);
    setKeep((k) => (on ? [...(k || []), key] : (k || []).filter((x) => x !== key)));
  };

  const upload = async () => {
    if (!file) return;
    setUploading(true);
    try {
      const r = await api.upload(file, app.chart);
      toast({ status: 'normal', title: `${r.name} ${r.version}`, message: r.result === 'created' ? 'Uploaded to ChartMuseum.' : 'Already in ChartMuseum.' });
      setFile(null);
      await loadVersions();
      setTarget(r.version); setKeep(null); setYamlEdited(false);
    } catch (e) {
      toast({ status: 'critical', title: 'Upload failed', message: e.message });
    } finally {
      setUploading(false);
    }
  };

  const startPrepull = async () => {
    try {
      const r = await api.prepull(app, { images: analysis?.plannedImages || [], pullSecrets: analysis?.pullSecrets || [] });
      setPrepull({ ...r, status: [], done: false });
    } catch (e) {
      toast({ status: 'critical', title: 'Pre-pull failed', message: e.message });
    }
  };

  const exportPlan = async () => {
    try {
      const ex = await api.exportPlan(app, { target, keep: keep || [], mode, timeout, backoffLimit: Number(backoff),
        plannedImages: analysis?.plannedImages || [], pins });
      download(`${app.chart}-${detail.running || detail.wanted}-to-${target}.plan.json`, ex);
    } catch (e) {
      toast({ status: 'critical', title: 'Export failed', message: e.message });
    }
  };

  const importPlan = async (f) => {
    try {
      const p = JSON.parse(await f.text());
      if (p.kind !== 'FrameworkUpgradePlan') throw new Error('not a Framework Upgrader plan file');
      if (p.chart !== app.chart) throw new Error(`plan is for chart ${p.chart}, this app uses ${app.chart}`);
      setPromotion(p); setYamlEdited(false);
      setTarget(p.target); setKeep(p.decisions.keep); setMode(p.decisions.mode || 'full'); setPins(p.decisions.pins || []);
      if (p.decisions.timeout) setTimeoutV(p.decisions.timeout);
      if (p.decisions.backoffLimit != null) setBackoff(String(p.decisions.backoffLimit));
      toast({ status: 'normal', title: 'Plan imported', message: `${p.from} → ${p.target} from ${p.exportedBy}. Rendered images are compared with the exported ones.` });
    } catch (e) {
      toast({ status: 'critical', title: 'Import failed', message: e.message });
    }
  };

  const doApply = async () => {
    setApplying(true);
    try {
      const r = await api.apply(app, {
        target, yaml, resourceVersion: plan?.resourceVersion, timeout, backoffLimit: Number(backoff), force,
        dump, acceptImmutable, expectedImages: analysis?.plannedImages, risky, note,
        scheduleAt: scheduleAt ? new Date(scheduleAt).toISOString() : null,
      });
      setShowConfirm(false);
      if (r.queued) {
        onQueued?.();
        toast({ status: 'info', title: r.request.state === 'pending' ? 'Sent for approval' : 'Scheduled',
          message: `${app.label}: ${detail.wanted} → ${target}${r.request.scheduleAt ? ` at ${new Date(r.request.scheduleAt).toLocaleString()}` : ''}. See Approvals.` });
      } else {
        toast({ status: 'normal', title: 'Upgrade started', message: `${app.label}: ${detail.wanted} → ${target}. Follow it in Status & logs.` });
        onApplied();
      }
    } catch (e) {
      setShowConfirm(false);
      toast({ status: 'critical', title: 'Apply failed', message: e.message });
    } finally {
      setApplying(false);
    }
  };

  const siteCols = useMemo(() => [
    { property: 'keep', header: <Text size="small" weight="bold">Keep</Text>, size: 'xsmall',
      render: (d) => <CheckBox checked={(keep || []).includes(d.key)} onChange={(e) => toggleKeep(d.key, e.target.checked)} /> },
    { property: 'key', header: 'Setting', primary: true,
      render: (d) => (
        <Box gap="xxsmall">
          <Text size="small" weight={600} style={{ fontFamily: 'Menlo, Consolas, monospace' }}>{d.key}</Text>
          <Box direction="row" gap="xsmall" wrap>
            {d.isImage && <Tag size="xsmall" value="image pin" />}
            {d.isList && <Tag size="xsmall" value="list – replaces chart list" />}
            {d.placeholder && <Tag size="xsmall" value="${placeholder}" />}
            {d.missingInNew && <Tag size="xsmall" value="not in new chart" />}
            {(pb.immutableValues || []).includes(d.key) && <Tag size="xsmall" value="must never change" />}
          </Box>
        </Box>
      ) },
    { property: 'value', header: 'Your value', size: 'small', render: (d) => <Text size="small" wordBreak="break-all">{d.value}</Text> },
    { property: 'oldDefault', header: `Default ${plan?.baseline || ''} (installed)`, render: (d) => <Text size="small" color="text-weak" wordBreak="break-all">{d.oldDefault}</Text> },
    { property: 'newDefault', header: `Default ${plan?.target || ''} (target)`, render: (d) => <Text size="small" color="text-weak" wordBreak="break-all">{d.newDefault}</Text> },
  ], [keep, plan]); // eslint-disable-line react-hooks/exhaustive-deps

  const dirTag = plan && ({ up: `Upgrade ${plan.baseline} → ${plan.target}`, down: `Downgrade ${plan.baseline} → ${plan.target}`, same: 'Values-only update', retry: `Retry upgrade ${plan.baseline} → ${plan.target}` }[plan.direction]);
  const immutable = plan?.immutable || [];
  const applyDisabled = !me?.canWrite || !plan || !confirmBackup || (busy && !force) || loading || (immutable.length && !acceptImmutable);

  return (
    <Box gap="medium" pad={{ vertical: 'medium' }} flex={false}>
      {err && <Notification status="critical" title="Something went wrong" message={err} onClose={() => setErr('')} />}

      {(pb.name || (detail.dependencies || []).length > 0) && (
        <Card background="background-front" elevation="small" round="small" flex={false} data-tour="playbook">
          <CardBody pad="medium" gap="xsmall">
            <SectionTitle title={`Playbook: ${pb.name || 'generic'}`} subtitle="Built-in upgrade rules for this chart - add or override your own in the chart value playbooks" />
            {(pb.notes || []).map((n) => <Text key={n} size="small">• {n}</Text>)}
            {(detail.dependencies || []).map((d) => (
              <Text key={d.dependsOn} size="small" color="text-weak">Depends on {d.dependsOn}: {d.apps.length ? d.apps.map((a) => `${a.label} (${a.state})`).join(', ') : 'not installed'}</Text>
            ))}
          </CardBody>
        </Card>
      )}

      {/* step 1 */}
      <Card background="background-front" elevation="small" round="small" flex={false} data-tour="upgrade-step1">
        <CardBody pad="medium" gap="medium">
          <Box direction="row" justify="between" align="center">
            <SectionTitle step="1" title="Choose the target version" subtitle={`Chart ${app.chart} in ChartMuseum`} />
            <Box direction="row" gap="small">
              <FileInput name="plan" accept=".json" plain messages={{ browse: 'Import plan', dropPrompt: '' }}
                onChange={(e, { files }) => files?.[0] && importPlan(files[0])} />
            </Box>
          </Box>
          <Box direction="row-responsive" gap="large" align="start">
            <Box width="360px" flex={false} gap="xsmall">
              <Text size="small" weight={500}>Target version</Text>
              <Select options={versions.map((v) => v.version)} value={target}
                onChange={({ option }) => { setTarget(option); setKeep(null); setYamlEdited(false); setPromotion(null); }}
                placeholder={versions.length ? 'Select a version' : 'No versions found'} />
              {plan && plan.baseline !== plan.current && (
                <Text size="xsmall" color="text-weak">Comparing stored values with the running {plan.baseline} (last upgrade to {plan.current} did not complete).</Text>
              )}
              {dirTag && (
                <Box direction="row" gap="xsmall" align="center">
                  <Tag size="small" value={dirTag} />
                  {plan?.targetAppVersion && <Text size="xsmall" color="text-weak">appVersion {plan.targetAppVersion}</Text>}
                </Box>
              )}
              {promotion && <Tag size="small" icon={<DocumentUpload size="small" />} value={`Imported plan from ${promotion.exportedBy}`} />}
            </Box>
            <Box flex gap="xsmall">
              <Text size="small" weight={500}>Or upload a new chart package</Text>
              <Box direction="row" gap="small" align="start">
                <Box flex>
                  <FileInput name="chart" accept=".tgz,.gz" messages={{ dropPrompt: 'Drop a chart .tgz here or', browse: 'browse' }}
                    onChange={(e, { files }) => setFile(files?.[0] || null)} />
                </Box>
                <Button primary icon={<Upload />} label="Upload" onClick={upload} disabled={!file || !me?.canWrite} busy={uploading} />
              </Box>
            </Box>
          </Box>
          {plan?.direction === 'down' && <Notification status="warning" message="Downgrade: database migrations made by the newer version are not reverted." />}
          {plan?.noOldChart && <Notification status="warning" message={`The installed chart ${app.chart}-${plan.baseline} is not in ChartMuseum, so site changes cannot be separated from old defaults: every stored value is kept. Re-upload it for a precise plan.`} />}
        </CardBody>
      </Card>

      {target && <PreflightCard app={app} target={target} />}

      {/* step 2 */}
      <Card background="background-front" elevation="small" round="small" flex={false} data-tour="upgrade-step2">
        <CardBody pad="medium" gap="medium">
          <Box direction="row" justify="between" align="center">
            <SectionTitle step="2" title="Review the plan" subtitle="New chart defaults + the site changes you keep. Image pins are unticked so the new image is used." />
            <Box direction="row" gap="small" align="center">
              {loading && <Spinner size="small" />}
              {F.appInsight && <Button icon={<Pin />} label="Pin what's running" onClick={() => setShowPins(true)} secondary size="small" />}
            </Box>
          </Box>
          {plan && (
            <Box direction="row" gap="small" wrap>
              <Tag value={`${plan.site.length} site changes`} />
              <Tag value={`${(keep || []).length} kept`} />
              <Tag value={`${plan.newDefaults.length} new defaults`} />
              {!!pins.length && <Tag value={`${pins.length} pinned image(s)`} onClick={() => setPins([])} />}
            </Box>
          )}
          {!!immutable.length && (
            <Notification status="critical" title="Values that must never change would change"
              message={`${immutable.map((v) => v.key).join(', ')} – keep the current value (tick it) unless you know what you are doing.`} />
          )}
          {plan && plan.site.length > 0 && (
            <DataTable columns={siteCols} data={plan.site} primaryKey="key" verticalAlign="top" pad={{ horizontal: 'small', vertical: 'xsmall' }} border={{ body: 'bottom' }} />
          )}
          {plan && plan.site.length === 0 && <Notification status="normal" message="No site changes: your stored values equal the chart defaults." />}
          {plan && (
            <Accordion multiple>
              <AccordionPanel label={<Box pad="small"><Text weight={600}>New chart defaults that will apply ({plan.newDefaults.length})</Text></Box>}>
                <Box pad="small">
                  {plan.newDefaults.length ? (
                    <DataTable data={plan.newDefaults} primaryKey="key" pad="xsmall" columns={[
                      { property: 'key', header: 'Setting', render: (d) => <Text size="small" style={{ fontFamily: 'Menlo, Consolas, monospace' }}>{d.key}</Text> },
                      { property: 'old', header: 'Before', render: (d) => <Text size="small" color="text-weak">{d.old}</Text> },
                      { property: 'new', header: 'After', render: (d) => <Text size="small" weight={500}>{d.new}</Text> },
                    ]} />
                  ) : <Text size="small" color="text-weak">None.</Text>}
                </Box>
              </AccordionPanel>
              {!!(plan.secrets || []).length && (
                <AccordionPanel label={<Box pad="small"><Text weight={600}>Plain-text secrets in values ({plan.secrets.length})</Text></Box>}>
                  <Box pad="small" gap="xsmall">
                    <Text size="small">These are stored in clear text in the app config (and in backups). Move them to a Kubernetes Secret
                      (or the OpenBao / External Secrets tiles) and reference it from the chart.</Text>
                    <Text size="small" style={{ fontFamily: 'Menlo, monospace' }}>{plan.secrets.map((s) => s.key).join(' · ')}</Text>
                  </Box>
                </AccordionPanel>
              )}
            </Accordion>
          )}
          <Box gap="xsmall" data-tour="upgrade-mode">
            <Text size="small" weight={500}>Store in spec.values</Text>
            <RadioButtonGroup name="mode" direction="row-responsive" gap="medium" value={mode}
              onChange={(e) => { setMode(e.target.value); setYamlEdited(false); }}
              options={[
                { value: 'full', label: 'Full – new values.yaml + your changes (safe default)' },
                { value: 'minimal', label: 'Minimal – only your changes + ${placeholders} (future upgrades one-click)' },
              ]} />
          </Box>
          <Box gap="xsmall">
            <Box direction="row" justify="between" align="center">
              <Text size="small" weight={500}>Resulting spec.values {yamlEdited && <Tag size="xsmall" value="edited" />}</Text>
              {yamlEdited && <Button size="small" label="Reset to generated" onClick={() => { setYamlEdited(false); setYaml(plan?.yaml || ''); }} />}
            </Box>
            <TextArea value={yaml} onChange={(e) => { setYaml(e.target.value); setYamlEdited(true); }} rows={14} resize="vertical"
              style={{ fontFamily: 'Menlo, Consolas, monospace', fontSize: 12.5 }} />
          </Box>
        </CardBody>
      </Card>

      {target && <RisksCard app={app} me={me} analysis={analysis} loading={analyzing} />}

      {target && <BeforeChecklist app={app} target={target} onGuide={onGuide} />}

      {/* step 3 */}
      <Card background="background-front" elevation="small" round="small" flex={false} data-tour="upgrade-step3">
        <CardBody pad="medium" gap="medium">
          <Box direction="row" justify="between" align="center">
            <SectionTitle step="3" title="Apply" subtitle="One patch to the app config → exactly one helm upgrade. A backup is saved first." />
            <Button icon={<Download />} label="Export plan" onClick={exportPlan} disabled={!plan} size="small" secondary
              tip="Save the decisions and expected images to replay on another cluster" />
          </Box>
          <Box direction="row-responsive" gap="medium" wrap>
            <Box width="180px" gap="xsmall">
              <Text size="small" weight={500}>Helm timeout</Text>
              <TextInput value={timeout} onChange={(e) => setTimeoutV(e.target.value)} />
            </Box>
            <Box width="180px" gap="xsmall">
              <Text size="small" weight={500}>Attempts</Text>
              <TextInput type="number" min={0} max={10} value={backoff} onChange={(e) => setBackoff(e.target.value)} />
            </Box>
            <Box width="280px" gap="xsmall">
              <Text size="small" weight={500}>Schedule (optional)</Text>
              <TextInput type="datetime-local" icon={<Clock />} value={scheduleAt} onChange={(e) => setScheduleAt(e.target.value)} />
            </Box>
            <Box flex gap="xsmall">
              <Text size="small" weight={500}>Note</Text>
              <TextInput placeholder="why / change ticket" value={note} onChange={(e) => setNote(e.target.value)} />
            </Box>
          </Box>
          {(pb.timeout || pb.attempts) && <Text size="xsmall" color="text-weak">Playbook suggests timeout {pb.timeout || '–'} × {pb.attempts ?? '–'} attempt(s).</Text>}

          {F.prePull && (
            <Box direction="row" gap="small" align="center" wrap>
              <Button label="Pre-pull new images" onClick={startPrepull} disabled={!analysis?.plannedImages?.length || !me?.canWrite} secondary size="small" />
              {prepull && (prepull.status || []).map((s) => (
                <Tag key={s.pod} size="xsmall" value={`${s.image.split('/').pop()}: ${s.state}${s.reason ? ` (${s.reason})` : ''}`} />
              ))}
              {prepull && !prepull.done && <Spinner size="xsmall" />}
            </Box>
          )}
          {busy && <Notification status="warning" title={`State is ${detail.state}`} message="The operator is working on this framework. Applying now starts a new run on top. Wait, or use Stop in Status & logs." />}
          {critical && <Notification status="critical" title="Critical risks in the plan" message="Review Risks & changes above before applying. Use 'Pin what's running' for database images." />}
          {needsApproval && <Notification status="info" message="This change needs approval: it will be queued and applied after an approver accepts it." />}
          <Box gap="small">
            {F.dbBackup && <CheckBox checked={dump} onChange={(e) => setDump(e.target.checked)} label="Dump the app's databases before applying (stored by this tool)" />}
            {!!immutable.length && <CheckBox checked={acceptImmutable} onChange={(e) => setAcceptImmutable(e.target.checked)} label="I really want to change values marked 'must never change'" />}
            <CheckBox checked={confirmBackup} onChange={(e) => setConfirmBackup(e.target.checked)}
              label="I have a backup of this framework's data. Database migrations are not rolled back if the upgrade fails." />
            {busy && <CheckBox checked={force} onChange={(e) => setForce(e.target.checked)} label="Apply even though it is not ready" />}
          </Box>
          <Box direction="row" gap="small" align="center">
            <Button primary icon={<FormUp />} disabled={applyDisabled} onClick={() => setShowConfirm(true)}
              label={`${needsApproval ? 'Request' : scheduleAt ? 'Schedule' : 'Apply'} ${detail.wanted} → ${target || '…'}`} />
            {!me?.canWrite && <Text size="small" color="text-weak">Read-only: you are not in access.allowedUsers.</Text>}
          </Box>
        </CardBody>
      </Card>

      {showPins && <PinsDialog app={app} onClose={() => setShowPins(false)}
        onApply={(sel) => { setShowPins(false); setYamlEdited(false); setPins(sel); }} />}

      {showConfirm && (
        <Layer onEsc={() => setShowConfirm(false)} onClickOutside={() => setShowConfirm(false)} modal>
          <Box pad="medium" gap="medium" width="medium">
            <Box direction="row" gap="small" align="center">
              <Alert color={critical ? 'status-critical' : 'status-warning'} />
              <Text size="large" weight="bold">{needsApproval ? 'Request approval for' : scheduleAt ? 'Schedule' : 'Apply to'} {app.label}?</Text>
            </Box>
            <Box gap="xsmall">
              <Text>Version <b>{detail.wanted}</b> → <b>{target}</b></Text>
              <Text size="small">{(keep || []).length} site changes kept · {pins.length} pins · mode <b>{mode}</b>{yamlEdited ? ' · manually edited' : ''}</Text>
              <Text size="small">Timeout {timeout} × {backoff} attempt(s){dump ? ' · database dump first' : ''}</Text>
              {scheduleAt && <Text size="small">At {new Date(scheduleAt).toLocaleString()}</Text>}
              {critical && <Text size="small" color="status-critical" weight="bold">{(analysis.flags || []).filter((f) => f.level === 'critical').length} critical risk(s) open</Text>}
            </Box>
            <Box direction="row" justify="end" gap="small">
              <Button label="Cancel" onClick={() => setShowConfirm(false)} />
              <Button primary label={needsApproval ? 'Request' : scheduleAt ? 'Schedule' : 'Apply'} onClick={doApply} busy={applying} />
            </Box>
          </Box>
        </Layer>
      )}
    </Box>
  );
}
