import React, { useState } from 'react';
import { Box, Button, Card, CardBody, CheckBox, DataTable, Text } from 'grommet';
import { Book, FormDown, FormUp } from 'grommet-icons';
import { AFTER, AUTHOR, BEFORE, DURING, GOTCHAS, HOW, ON_FAILURE, SAFE } from '../guide.js';
import { SectionTitle } from './common.jsx';

const Panel = ({ children, ...rest }) => (
  <Card background="background-front" elevation="small" round="small" flex={false} {...rest}>
    <CardBody pad="medium" gap="small">{children}</CardBody>
  </Card>
);

const Bullets = ({ items, ordered }) => (
  <Box gap="xsmall">
    {items.map((t, i) => (
      <Box key={i} direction="row" gap="small" align="start">
        <Text size="small" weight="bold" color="brand" style={{ minWidth: 18 }}>{ordered ? `${i + 1}.` : '•'}</Text>
        <Text size="small">{t}</Text>
      </Box>
    ))}
  </Box>
);

export function GuideView() {
  return (
    <Box gap="medium" pad={{ vertical: 'medium' }} flex={false}>
      <SectionTitle title="Upgrade guide" subtitle="What to keep in mind before, during and after upgrading any framework" />

      <Panel>
        <Text weight="bold">How an upgrade really works</Text>
        <Text size="small">{HOW.lead} Helm merges two layers:</Text>
        <Bullets ordered items={HOW.layers} />
        <Text size="small" color="text-weak">{HOW.note}</Text>
        <Box gap="xsmall" margin={{ top: 'xsmall' }}>
          {HOW.platform.map(([k, v]) => <Text key={k} size="small"><b>{k}:</b> {v}</Text>)}
        </Box>
      </Panel>

      <Box direction="row-responsive" gap="medium">
        <Panel flex>
          <Text weight="bold">Before</Text>
          <Text size="small" color="text-weak">Change the chart version and the values in one edit: one Helm run, no in-between state.</Text>
          <Box gap="xsmall">
            {BEFORE.map((b) => (
              <Box key={b.id} direction="row" gap="small" align="start">
                <Text size="small" weight="bold" color="brand">•</Text>
                <Box><Text size="small">{b.text}</Text><Text size="xsmall" color="text-weak">In this tool: {b.tool}</Text></Box>
              </Box>
            ))}
          </Box>
        </Panel>
        <Box gap="medium" flex>
          <Panel><Text weight="bold">During</Text><Bullets items={DURING} /></Panel>
          <Panel><Text weight="bold">After</Text><Bullets items={AFTER} /></Panel>
        </Box>
      </Box>

      <Panel>
        <Text weight="bold">Common gotchas</Text>
        <DataTable data={GOTCHAS.map(([g, s, c, p]) => ({ g, s, c, p }))} primaryKey="g" pad="xsmall" columns={[
          { property: 'g', header: 'Gotcha', size: '18%', render: (r) => <Text size="small" weight={600}>{r.g}</Text> },
          { property: 's', header: 'Symptom', size: '26%', render: (r) => <Text size="small">{r.s}</Text> },
          { property: 'c', header: 'Cause', size: '26%', render: (r) => <Text size="small" color="text-weak">{r.c}</Text> },
          { property: 'p', header: 'Prevention', size: '30%', render: (r) => <Text size="small">{r.p}</Text> },
        ]} />
      </Panel>

      <Box direction="row-responsive" gap="medium">
        <Panel flex>
          <Text weight="bold">When an upgrade fails</Text>
          <Text size="small" color="text-weak">Revert the app config, not the Helm release: the operator keeps retrying whatever the wanted version says.</Text>
          <Box gap="xsmall">
            {ON_FAILURE.map(([k, v], i) => <Text key={k} size="small"><b>{i + 1}. {k}.</b> {v}</Text>)}
          </Box>
        </Panel>
        <Panel flex>
          <Text weight="bold">What is safe to touch</Text>
          <DataTable data={SAFE.map(([o, s]) => ({ o, s }))} primaryKey="o" pad="xsmall" columns={[
            { property: 'o', header: 'Object', render: (r) => <Text size="small">{r.o}</Text> },
            { property: 's', header: 'Safe to change?', render: (r) => <Text size="small" weight={600}>{r.s}</Text> },
          ]} />
        </Panel>
      </Box>

      <Panel>
        <Text weight="bold">For chart authors</Text>
        <Text size="small" color="text-weak">A chart that follows these rules survives a plain upgrade even when the stored values are a full frozen copy.</Text>
        <Box gap="xsmall">
          {AUTHOR.map(([k, v], i) => <Text key={k} size="small"><b>{i + 1}. {k}.</b> {v}</Text>)}
        </Box>
      </Panel>
    </Box>
  );
}

// Checklist shown in the Upgrade tab before step 3. Ticks are per app and per target, kept in this browser only.
export function BeforeChecklist({ app, target, onGuide }) {
  const key = `fu-checklist:${app?.ns || '_'}/${app?.name}:${target || ''}`;
  const load = () => { try { return JSON.parse(localStorage.getItem(key) || '{}'); } catch { return {}; } };
  const [ticks, setTicks] = useState(load);
  const [open, setOpen] = useState(true);
  React.useEffect(() => { setTicks(load()); }, [key]); // eslint-disable-line react-hooks/exhaustive-deps
  const toggle = (id) => {
    const next = { ...ticks, [id]: !ticks[id] };
    setTicks(next);
    try { localStorage.setItem(key, JSON.stringify(next)); } catch { /* storage unavailable */ }
  };
  const done = BEFORE.filter((b) => ticks[b.id]).length;
  return (
    <Panel data-tour="checklist">
      <Box direction="row" justify="between" align="center" gap="small" wrap>
        <Box>
          <Text weight="bold">Before you upgrade</Text>
          <Text size="small" color="text-weak">{done} of {BEFORE.length} checked · a reminder, it does not block Apply</Text>
        </Box>
        <Box direction="row" gap="small">
          <Button size="small" icon={<Book size="small" />} label="Full guide" onClick={onGuide} />
          <Button size="small" icon={open ? <FormUp /> : <FormDown />} a11yTitle={open ? 'Collapse' : 'Expand'} onClick={() => setOpen(!open)} />
        </Box>
      </Box>
      {open && (
        <Box gap="xsmall" margin={{ top: 'xsmall' }}>
          {BEFORE.map((b) => (
            <Box key={b.id} direction="row" gap="small" align="start">
              <CheckBox checked={!!ticks[b.id]} onChange={() => toggle(b.id)} a11yTitle={b.text} />
              <Box>
                <Text size="small" style={ticks[b.id] ? { textDecoration: 'line-through', opacity: 0.6 } : undefined}>{b.text}</Text>
                <Text size="xsmall" color="text-weak">In this tool: {b.tool}</Text>
              </Box>
            </Box>
          ))}
        </Box>
      )}
    </Panel>
  );
}
