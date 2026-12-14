import React, { useMemo, useState } from 'react';
import { Box, Button, CheckBox, Text, TextInput } from 'grommet';
import { Search, Refresh } from 'grommet-icons';
import { AppAvatar, StateBadge } from './common.jsx';

export default function Sidebar({ apps, selected, onSelect, onRefresh, loading }) {
  const [q, setQ] = useState('');
  const [importedOnly, setImportedOnly] = useState(true);
  const list = useMemo(() => {
    let l = apps || [];
    if (importedOnly && l.some((a) => a.imported)) l = l.filter((a) => a.imported);
    if (q) {
      const s = q.toLowerCase();
      l = l.filter((a) => `${a.label} ${a.chart} ${a.installNs}`.toLowerCase().includes(s));
    }
    return l;
  }, [apps, q, importedOnly]);

  return (
    <Box
      width={{ min: '320px', max: '340px' }}
      fill="vertical"
      background="background-back"
      border={{ side: 'right', color: 'border-weak' }}
      flex={false}
    >
      <Box pad="medium" gap="small" flex={false} data-tour="sidebar-filter">
        <Box direction="row" justify="between" align="center">
          <Text weight="bold" color="text-strong">Frameworks</Text>
          <Button icon={<Refresh size="small" />} onClick={onRefresh} busy={loading} a11yTitle="Refresh" tip="Refresh" />
        </Box>
        <TextInput icon={<Search />} placeholder="Search frameworks" value={q} onChange={(e) => setQ(e.target.value)} />
        <CheckBox toggle label={<Text size="small">Imported frameworks only</Text>} checked={importedOnly}
          onChange={(e) => setImportedOnly(e.target.checked)} />
      </Box>
      <Box overflow="auto" pad={{ horizontal: 'small', bottom: 'medium' }} gap="xsmall" flex data-tour="sidebar-list">
        {list.map((a) => {
          const active = selected && a.ns === selected.ns && a.name === selected.name;
          const mismatch = a.running && a.wanted !== a.running;
          return (
            <Box
              key={`${a.ns}/${a.name}`}
              direction="row"
              gap="small"
              align="center"
              pad={{ horizontal: 'small', vertical: 'small' }}
              round="small"
              background={active ? 'background-front' : undefined}
              border={active ? { color: 'brand', size: 'small', side: 'left' } : { color: 'transparent', size: 'small', side: 'left' }}
              elevation={active ? 'small' : 'none'}
              hoverIndicator="background-contrast"
              onClick={() => onSelect(a)}
              style={{ cursor: 'pointer' }}
              flex={false}
            >
              <AppAvatar app={a} size="36px" />
              <Box flex>
                <Text weight={600} color="text-strong" truncate>{a.label}</Text>
                <Text size="xsmall" color="text-weak" truncate>
                  {a.chart} · {a.running || '?'}{mismatch ? ` → ${a.wanted}` : ''}
                </Text>
              </Box>
              <StateBadge state={a.state} size="small" />
            </Box>
          );
        })}
        {!list.length && <Text size="small" color="text-weak" margin="small">No frameworks found.</Text>}
      </Box>
    </Box>
  );
}
