import React, { useCallback, useEffect, useState } from 'react';
import { Box, Card, CardBody, Notification, Spinner, Tab, Tabs, Text } from 'grommet';
import { api } from './api.js';
import AppHeader from './components/AppHeader.jsx';
import Sidebar from './components/Sidebar.jsx';
import UpgradeTab from './components/UpgradeTab.jsx';
import StatusTab from './components/StatusTab.jsx';
import HistoryTab from './components/HistoryTab.jsx';
import ValuesTab from './components/ValuesTab.jsx';
import Tour from './components/Tour.jsx';
import { ActivityView, ApprovalsView, FleetView } from './components/Views.jsx';
import { GuideView } from './components/Guide.jsx';
import { AppAvatar, StateBadge, Stat } from './components/common.jsx';

export default function App() {
  const [me, setMe] = useState(null);
  const [apps, setApps] = useState([]);
  const [sel, setSel] = useState(null);
  const [detail, setDetail] = useState(null);
  const [tab, setTab] = useState(0);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState('');
  const [toastMsg, setToastMsg] = useState(null);
  const [tourOpen, setTourOpen] = useState(false);
  const [view, setView] = useState('frameworks');
  const [pending, setPending] = useState(0);

  const toast = useCallback((t) => setToastMsg(t), []);

  const loadApps = useCallback(async () => {
    setLoading(true);
    try {
      const a = await api.apps();
      setApps(a);
      setSel((s) => (s && a.find((x) => x.ns === s.ns && x.name === s.name)) || a.find((x) => x.imported) || a[0] || null);
      setErr('');
    } catch (e) {
      setErr(e.message);
    } finally {
      setLoading(false);
    }
  }, []);

  const loadDetail = useCallback(async () => {
    if (!sel) return;
    try {
      setDetail(await api.app(sel));
    } catch (e) {
      setErr(e.message);
    }
  }, [sel]);

  const loadPending = useCallback(() => api.requests().then((r) => setPending(r.filter((x) => x.state === 'pending').length)).catch(() => {}), []);
  useEffect(() => { api.me().then(setMe).catch(() => setMe(null)); loadApps(); loadPending(); }, [loadApps, loadPending]);
  useEffect(() => { setDetail(null); loadDetail(); }, [sel?.ns, sel?.name]); // eslint-disable-line react-hooks/exhaustive-deps

  // start the tour once per browser, after the first framework has loaded
  useEffect(() => {
    if (!detail) return;
    let seen = false;
    try { seen = window.localStorage.getItem('fu-tour-seen') === '1'; } catch { /* storage blocked */ }
    if (!seen) setTourOpen(true);
  }, [!!detail]); // eslint-disable-line react-hooks/exhaustive-deps
  const closeTour = useCallback(() => {
    setTourOpen(false);
    try { window.localStorage.setItem('fu-tour-seen', '1'); } catch { /* storage blocked */ }
  }, []);

  const refreshAll = useCallback(() => { loadApps(); loadDetail(); }, [loadApps, loadDetail]);
  const afterApply = useCallback(() => { refreshAll(); loadPending(); setTab(1); }, [refreshAll, loadPending]);

  return (
    <Box fill background="background-back">
      <AppHeader me={me} onTour={() => { setView('frameworks'); setTourOpen(true); }} view={view} setView={setView} pending={pending} />
      <Box direction="row" flex overflow="hidden">
        {view === 'frameworks' && <Sidebar apps={apps} selected={sel} onSelect={(a) => { setSel(a); setTab(0); }} onRefresh={refreshAll} loading={loading} />}
        <Box flex overflow="auto" pad={{ horizontal: 'large', vertical: 'medium' }}>
          {err && <Box margin={{ bottom: 'medium' }}><Notification status="critical" title="Error" message={err} onClose={() => setErr('')} /></Box>}
          {view === 'fleet' && <Box width={{ max: '1400px' }} fill="horizontal" alignSelf="center" flex={false}><FleetView onOpen={(r) => { setSel(apps.find((a) => a.ns === r.ns && a.name === r.name) || r); setTab(0); setView('frameworks'); }} /></Box>}
          {view === 'approvals' && <Box width={{ max: '1400px' }} fill="horizontal" alignSelf="center" flex={false}><ApprovalsView me={me} toast={toast} onChange={loadPending} /></Box>}
          {view === 'activity' && <Box width={{ max: '1400px' }} fill="horizontal" alignSelf="center" flex={false}><ActivityView /></Box>}
          {view === 'guide' && <Box width={{ max: '1400px' }} fill="horizontal" alignSelf="center" flex={false}><GuideView /></Box>}
          {view === 'frameworks' && !sel && !loading && <Text color="text-weak">No frameworks visible.</Text>}
          {view === 'frameworks' && sel && !detail && <Box align="center" pad="large"><Spinner size="medium" /></Box>}
          {view === 'frameworks' && sel && detail && (
            <Box width={{ max: '1400px' }} fill="horizontal" alignSelf="center" flex={false}>
              <Card background="background-front" elevation="small" round="small" flex={false}>
                <CardBody pad="medium" gap="medium" flex={false}>
                  <Box direction="row" gap="medium" align="center" flex={false} data-tour="app-header">
                    <AppAvatar app={detail} size="56px" />
                    <Box flex>
                      <Text size="xlarge" weight="bold" color="text-strong">{detail.label}</Text>
                      <Text size="small" color="text-weak">
                        Chart <b>{detail.chart}</b> · installs into <b>{detail.installNs || '?'}</b> · EzAppConfig {detail.ns === '_' ? '(cluster)' : detail.ns}/{detail.name}
                      </Text>
                    </Box>
                    <StateBadge state={detail.state} size="medium" />
                  </Box>
                  <Box direction="row" gap="large" wrap border={{ side: 'top', color: 'border-weak' }} pad={{ top: 'medium' }} flex={false}>
                    <Stat tour="stat-wanted" label="Wanted" value={detail.wanted} sub="spec.chartVersion" />
                    <Stat tour="stat-running" label="Running" value={detail.running} sub="status.chartVersion" />
                    <Stat tour="stat-app" label="App version" value={detail.appVersion} sub="status.version" />
                    <Box direction="row" gap="large" data-tour="stat-timeout" flex={false}>
                      <Stat label="Helm timeout" value={detail.timeout || 'default'} sub="per attempt" />
                      <Stat label="Attempts" value={String(detail.backoffLimit ?? '–')} sub="backoffLimit" />
                    </Box>
                  </Box>
                  {detail.running && detail.wanted !== detail.running && (
                    <Notification status="warning" title={`Wanted ${detail.wanted}, running ${detail.running}`}
                      message="An upgrade is in progress, or it failed and was rolled back. See Status & logs, or stop it from History." />
                  )}
                </CardBody>
              </Card>
              <Box margin={{ top: 'medium' }} style={{ position: 'relative' }}>
                <Box data-tour="tabs" alignSelf="start" style={{ position: 'absolute', top: 0, left: 0, height: 48, width: 600, pointerEvents: 'none' }} />
                <Tabs activeIndex={tab} onActive={setTab} justify="start">
                  <Tab title="Upgrade"><UpgradeTab app={sel} detail={detail} me={me} onApplied={afterApply} onQueued={loadPending} onGuide={() => setView('guide')} toast={toast} /></Tab>
                  <Tab title="Status & logs"><StatusTab app={sel} detail={detail} me={me} onRefresh={loadDetail} toast={toast} /></Tab>
                  <Tab title="History & rollback"><HistoryTab app={sel} detail={detail} me={me} onApplied={afterApply} toast={toast} /></Tab>
                  <Tab title="Values analysis"><ValuesTab app={sel} detail={detail} /></Tab>
                </Tabs>
              </Box>
            </Box>
          )}
        </Box>
      </Box>
      <Tour open={tourOpen} onClose={closeTour} setTab={setTab} />
      {toastMsg && (
        <Notification toast={{ autoClose: true, position: 'bottom-right' }} status={toastMsg.status}
          title={toastMsg.title} message={toastMsg.message} onClose={() => setToastMsg(null)} />
      )}
    </Box>
  );
}
