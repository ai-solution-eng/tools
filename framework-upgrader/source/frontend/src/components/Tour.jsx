import React, { useCallback, useEffect, useLayoutEffect, useState } from 'react';
import { Box, Button, Text } from 'grommet';
import { Close } from 'grommet-icons';

// Each step points at an element with data-tour="<target>". `tab` switches the main tabs first.
export const TOUR_STEPS = [
  { title: 'Welcome to Framework Upgrader',
    body: 'This tool upgrades frameworks imported into AI Essentials in ONE step: new chart version and values together, one helm run, with a backup you can restore. This tour shows every part of the screen and what to do there.' },
  { target: 'sidebar-list', title: 'Your frameworks',
    body: 'Every app imported into AI Essentials. The dot shows its state: green Ready, blue Upgrading, orange Retrying/Warning, red Error. "1.0.0 → 2.0.0" means an upgrade is pending or failed. Click one to work on it.' },
  { target: 'sidebar-filter', title: 'Search and filter',
    body: 'Search by name, chart or namespace. Turn off "Imported frameworks only" to also see built-in platform apps (look, but upgrade only what you imported).' },
  { target: 'app-header', title: 'The selected framework',
    body: 'Name, chart, the namespace it installs into and its EzAppConfig (the object PCAI keeps per app). The badge on the right is the current state reported by the PCAI operator.' },
  { target: 'stat-wanted', title: 'Wanted – the version you asked for',
    body: 'spec.chartVersion. Upgrade (here or in PCAI) changes this number first. It is a request, not yet reality.' },
  { target: 'stat-running', title: 'Running – the version really installed',
    body: 'status.chartVersion. The operator sets it only after helm succeeded. Wanted = Running means all good. Wanted ≠ Running means an upgrade is in progress or failed and was rolled back.' },
  { target: 'stat-app', title: 'App version',
    body: 'The application version inside the chart (appVersion), e.g. the LiteLLM image release. It changes together with Running.' },
  { target: 'stat-timeout', title: 'Helm timeout and attempts',
    body: 'How long helm waits for pods to become ready per attempt, and how many attempts the operator makes. A broken upgrade can block the tile for timeout × attempts (45m × 3 by default). You can lower both when you apply.' },
  { target: 'tabs', title: 'Four tabs',
    body: 'Upgrade: plan and apply. Status & logs: watch the helm run. History & rollback: undo. Values analysis: see which stored settings block new defaults.' },
  { target: 'upgrade-step1', tab: 0, title: 'Step 1 – choose the target version',
    body: 'Pick the version from ChartMuseum. New chart? Upload the .tgz here – it must be the same chart name. The tag tells you if it is an upgrade, downgrade, retry or values-only update.' },
  { target: 'preflight', tab: 0, title: 'Pre-flight checks',
    body: 'Before you change anything: is the operator idle, no helm Job running, no other app in the same namespace, both charts in ChartMuseum, app pods healthy, enough cluster capacity, dependencies ready. Red = fix first.' },
  { target: 'upgrade-step2', tab: 0, title: 'Step 2 – review the plan',
    body: 'Site changes are your settings that differ from the installed chart (passwords, salts, URLs, ${placeholders}). Ticked = kept. Image pins are unticked so the new image is used. "New chart defaults" lists what the new version brings.' },
  { target: 'upgrade-mode', tab: 0, title: 'What to store',
    body: 'Full (safe default): new values.yaml + your kept settings. Minimal: only your settings + ${placeholders} – after that even the plain PCAI Upgrade button brings new defaults. You can edit the resulting YAML below before applying.' },
  { target: 'risks', tab: 0, title: 'Risks & changes',
    body: 'Both chart versions are rendered and compared. Red rows are the dangerous ones: a database image going DOWN a version, a running version newer than planned, PVCs that would be deleted, immutable fields. Use "Pin what\'s running" on the plan to fix database images.' },
  { target: 'checklist', tab: 0, title: 'Before you upgrade',
    body: 'A checklist of what to do before every upgrade, with the part of this tool that helps for each item. Ticks are kept in your browser; it is a reminder and never blocks Apply. "Full guide" opens the upgrade guide.' },
  { target: 'upgrade-step3', tab: 0, title: 'Step 3 – apply',
    body: 'Optionally lower the helm timeout and attempts. Tick that you have a backup of the app data (database migrations are not rolled back), then Apply. Optionally dump the databases, pre-pull images, schedule it or send it for approval. A backup of the settings is saved first, then ONE patch triggers ONE helm upgrade.' },
  { target: 'stop-verify', tab: 1, title: 'Run control: Stop and Verify',
    body: 'Stop sets the wanted version back to the running one and ends the helm Job – the real cancel button. Verify checks state, pods, restarts, the planned images and the app health URL; it also runs automatically after every upgrade.' },
  { target: 'live-ns', tab: 1, title: 'Live namespace',
    body: 'Helm prints nothing until it finishes, so watch the app here: pods, restarts, the previous (crashed) container log and warning events like CrashLoopBackOff or "database files are incompatible".' },
  { target: 'status-tab', tab: 1, title: 'Status & logs',
    body: 'Wanted vs running, the last failure reason (kept even after the helm Job is gone) and the live helm log from ezapp-system. "Live" refreshes every few seconds – watch it after Apply.' },
  { target: 'history-tab', tab: 2, title: 'History & rollback',
    body: 'A backup is saved before every change made here. Select one and Restore to go back in one step. If an upgrade keeps failing, "Set back to <running>" stops it.' },
  { target: 'values-tab', tab: 3, title: 'Values analysis',
    body: 'Shows how many stored settings are just pinned copies of chart defaults (they block new defaults on a plain PCAI Upgrade) and suggests a minimal set of values.' },
  { target: 'nav', title: 'Fleet, Approvals, Activity, Guide',
    body: 'Fleet shows every framework with available updates, risks and pinned copies. Approvals holds changes waiting for a second person or a maintenance window. Activity is the audit trail of everything done here. Guide explains what to keep in mind before, during and after any upgrade, the common gotchas and what to do when one fails.' },
  { target: 'user', title: 'Who you are',
    body: 'Your signed-in identity. "Can apply changes" means you are allowed to upgrade and restore; otherwise the tile is view-only (set by access.allowedUsers).' },
  { target: 'tour-button', tab: 0, title: 'That is it',
    body: 'Start this tour again any time with this button. Tip: try it on the upgrade-probe app first.' },
];

const POP_W = 380;
const GAP = 14;

function place(rect, popH) {
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  if (!rect) return { left: (vw - POP_W) / 2, top: Math.max(40, (vh - popH) / 2) };
  const clampL = (l) => Math.min(Math.max(16, l), vw - POP_W - 16);
  if (rect.bottom + GAP + popH < vh) return { left: clampL(rect.left), top: rect.bottom + GAP };
  if (rect.top - GAP - popH > 0) return { left: clampL(rect.left), top: rect.top - GAP - popH };
  if (rect.right + GAP + POP_W < vw) return { left: rect.right + GAP, top: Math.min(Math.max(16, rect.top), vh - popH - 16) };
  return { left: clampL(rect.left - POP_W - GAP), top: Math.min(Math.max(16, rect.top), vh - popH - 16) };
}

export default function Tour({ open, onClose, setTab }) {
  const [i, setI] = useState(0);
  const [rect, setRect] = useState(null);
  const [popH, setPopH] = useState(220);
  const step = TOUR_STEPS[i];

  const measure = useCallback(() => {
    if (!step?.target) { setRect(null); return; }
    const el = document.querySelector(`[data-tour="${step.target}"]`);
    if (!el) { setRect(null); return; }
    const r = el.getBoundingClientRect();
    const pad = 6;
    setRect({ left: r.left - pad, top: r.top - pad, width: r.width + 2 * pad, height: r.height + 2 * pad,
      right: r.right + pad, bottom: r.bottom + pad });
  }, [step]);

  useEffect(() => { if (open) setI(0); }, [open]);

  useEffect(() => {
    if (!open || !step) return undefined;
    if (step.tab !== undefined) setTab(step.tab);
    const t1 = setTimeout(() => {
      const el = step.target && document.querySelector(`[data-tour="${step.target}"]`);
      if (el) el.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }, 120);
    const t2 = setTimeout(measure, 520);
    return () => { clearTimeout(t1); clearTimeout(t2); };
  }, [open, i]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!open) return undefined;
    const h = () => measure();
    window.addEventListener('resize', h);
    window.addEventListener('scroll', h, true);
    return () => { window.removeEventListener('resize', h); window.removeEventListener('scroll', h, true); };
  }, [open, measure]);

  const next = () => (i < TOUR_STEPS.length - 1 ? setI(i + 1) : onClose());
  const back = () => setI(Math.max(0, i - 1));

  useEffect(() => {
    if (!open) return undefined;
    const k = (e) => {
      if (e.key === 'Escape') onClose();
      if (e.key === 'ArrowRight' || e.key === 'Enter') next();
      if (e.key === 'ArrowLeft') back();
    };
    window.addEventListener('keydown', k);
    return () => window.removeEventListener('keydown', k);
  });

  useLayoutEffect(() => {
    const p = document.getElementById('tour-pop');
    if (p) setPopH(p.offsetHeight);
  }, [i, open]);

  if (!open || !step) return null;
  const pos = place(rect, popH);
  const last = i === TOUR_STEPS.length - 1;

  return (
    <div style={{ position: 'fixed', inset: 0, zIndex: 1000 }} role="dialog" aria-modal="true" aria-label="Guided tour">
      {/* dim layer with a spotlight hole */}
      {rect ? (
        <div style={{
          position: 'fixed', left: rect.left, top: rect.top, width: rect.width, height: rect.height,
          borderRadius: 10, boxShadow: '0 0 0 9999px rgba(17, 24, 39, 0.55)', outline: '2px solid #01A982',
          transition: 'all 250ms ease', pointerEvents: 'none',
        }}
        />
      ) : <div style={{ position: 'fixed', inset: 0, background: 'rgba(17, 24, 39, 0.55)' }} />}
      {/* clicks outside the popover do nothing (keeps the tour focused) */}
      <div style={{ position: 'fixed', inset: 0 }} />

      <Box
        id="tour-pop"
        background="background-front"
        round="medium"
        elevation="large"
        pad={{ horizontal: 'medium', top: 'medium', bottom: 'small' }}
        gap="small"
        width={`${POP_W}px`}
        style={{ position: 'fixed', left: pos.left, top: pos.top, transition: 'all 250ms ease' }}
      >
        <Box direction="row" justify="between" align="start" gap="small">
          <Text size="large" weight="bold" color="text-strong">{step.title}</Text>
          <Button icon={<Close size="small" />} onClick={onClose} a11yTitle="Close tour" plain />
        </Box>
        <Text size="medium" color="text">{step.body}</Text>
        <Box direction="row" justify="between" align="center" margin={{ top: 'small' }}>
          <Box gap="xxsmall" width="140px">
            <Box height="6px" round="full" background="border" overflow="hidden">
              <Box height="6px" round="full" background="brand"
                style={{ width: `${((i + 1) / TOUR_STEPS.length) * 100}%`, transition: 'width 250ms ease' }} />
            </Box>
            <Text size="xsmall" color="text-weak">Step {i + 1} of {TOUR_STEPS.length}</Text>
          </Box>
          <Box direction="row" gap="small" align="center">
            {i === 0
              ? <Button label="Skip" onClick={onClose} plain style={{ padding: '6px 10px' }} />
              : <Button label="Back" onClick={back} plain style={{ padding: '6px 10px' }} />}
            <Button primary label={last ? 'Done' : 'Next'} onClick={next} />
          </Box>
        </Box>
      </Box>
    </div>
  );
}
