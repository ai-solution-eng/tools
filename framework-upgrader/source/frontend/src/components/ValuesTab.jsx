import React, { useEffect, useMemo, useState } from 'react';
import { Box, Card, CardBody, DataTable, Meter, Notification, Select, Stack, Tag, Text } from 'grommet';
import { api } from '../api.js';
import { CodeBlock, SectionTitle } from './common.jsx';

const KIND = {
  pinned: { label: 'Pinned copy of default', color: 'status-warning' },
  override: { label: 'Override', color: 'blue' },
  placeholder: { label: '${placeholder}', color: 'purple' },
  extra: { label: 'Not in chart', color: 'status-critical' },
};

export default function ValuesTab({ app, detail }) {
  const [a, setA] = useState(null);
  const [err, setErr] = useState('');
  const [filter, setFilter] = useState('All');

  useEffect(() => {
    setA(null);
    api.analysis(app).then(setA).catch((e) => setErr(e.message));
  }, [app.ns, app.name, detail.resourceVersion]); // eslint-disable-line react-hooks/exhaustive-deps

  const counts = useMemo(() => {
    const c = { pinned: 0, override: 0, placeholder: 0, extra: 0 };
    (a?.rows || []).forEach((r) => { c[r.kind] += 1; });
    return c;
  }, [a]);
  const rows = (a?.rows || []).filter((r) => filter === 'All' || KIND[r.kind].label === filter);

  if (err) return <Box pad={{ vertical: 'medium' }}><Notification status="critical" message={err} /></Box>;
  if (!a) return <Box pad="medium"><Text color="text-weak">Loading…</Text></Box>;

  return (
    <Box gap="medium" pad={{ vertical: 'medium' }} flex={false} data-tour="values-tab">
      {!a.available && (
        <Notification status="warning" message={`${app.chart}-${detail.wanted}.tgz is not in ChartMuseum, so stored values cannot be compared with chart defaults.`} />
      )}
      <Box direction="row-responsive" gap="medium">
        <Card background="background-front" elevation="small" round="small" basis="1/3">
          <CardBody pad="medium" gap="medium" align="center">
            <SectionTitle title="spec.values health" />
            <Stack anchor="center">
              <Meter type="circle" size="small" thickness="medium" max={Math.max(a.total, 1)}
                values={Object.entries(counts).filter(([, v]) => v).map(([k, v]) => ({ value: v, color: KIND[k].color, label: KIND[k].label }))} />
              <Box align="center">
                <Text size="xxlarge" weight="bold">{a.total}</Text>
                <Text size="small" color="text-weak">stored keys</Text>
              </Box>
            </Stack>
            <Box gap="xsmall" fill="horizontal">
              {Object.entries(KIND).map(([k, v]) => (
                <Box key={k} direction="row" justify="between">
                  <Box direction="row" gap="xsmall" align="center">
                    <Box width="10px" height="10px" round="full" background={v.color} />
                    <Text size="small">{v.label}</Text>
                  </Box>
                  <Text size="small" weight="bold">{counts[k]}</Text>
                </Box>
              ))}
            </Box>
            {counts.pinned > 0 && (
              <Text size="small" color="text-weak" textAlign="center">
                {counts.pinned} keys will not follow new defaults on a plain PCAI Upgrade.
              </Text>
            )}
          </CardBody>
        </Card>
        <Card background="background-front" elevation="small" round="small" flex>
          <CardBody pad="medium" gap="small">
            <SectionTitle title="Suggested minimal spec.values" subtitle="Your changes + placeholders. Apply it from Upgrade → Minimal (same version) to make future upgrades one-click." />
            <CodeBlock height="300px">{a.minimal || '# nothing to keep'}</CodeBlock>
          </CardBody>
        </Card>
      </Box>
      <Card background="background-front" elevation="small" round="small" flex={false}>
        <CardBody pad="medium" gap="small">
          <Box direction="row" justify="between" align="center">
            <SectionTitle title="Every stored key" subtitle={`Compared with ${app.chart}-${a.baseline || detail.wanted} defaults (running chart)`} />
            <Box width="240px"><Select options={['All', ...Object.values(KIND).map((k) => k.label)]} value={filter} onChange={({ option }) => setFilter(option)} /></Box>
          </Box>
          <DataTable data={rows} primaryKey="key" pad="xsmall" paginate={{ step: 25 }} columns={[
            { property: 'key', header: 'Setting', render: (d) => <Text size="small" style={{ fontFamily: 'Menlo, Consolas, monospace' }}>{d.key}</Text> },
            { property: 'stored', header: 'Stored', render: (d) => <Text size="small" wordBreak="break-all">{d.stored}</Text> },
            { property: 'default', header: 'Chart default', render: (d) => <Text size="small" color="text-weak" wordBreak="break-all">{d.default}</Text> },
            { property: 'kind', header: 'Kind', render: (d) => <Tag size="xsmall" value={KIND[d.kind].label} /> },
          ]} />
        </CardBody>
      </Card>
    </Box>
  );
}
