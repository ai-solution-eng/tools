import React, { useState } from 'react';
import { Avatar, Box, Button, Header, Tag, Text, Tip } from 'grommet';
import { Upgrade, Lock, CircleQuestion } from 'grommet-icons';

// Drop the official HPE logo into frontend/public/ with this name; it replaces the neutral mark.
const BRAND_LOGO = '/brand-logo.svg';

function BrandMark() {
  const [failed, setFailed] = useState(false);
  if (!failed) {
    return (
      <img
        src={BRAND_LOGO}
        alt="Hewlett Packard Enterprise"
        style={{ height: 32 }}
        onError={() => setFailed(true)}
      />
    );
  }
  return (
    <Box width="32px" height="32px" round="full" background="brand" align="center" justify="center">
      <Upgrade size="small" color="white" />
    </Box>
  );
}

const NAV = [['frameworks', 'Frameworks'], ['fleet', 'Fleet'], ['approvals', 'Approvals'], ['activity', 'Activity'], ['guide', 'Guide']];

export default function AppHeader({ me, onTour, view, setView, pending }) {
  const initials = (me?.user || '?')
    .replace(/@.*/, '')
    .split(/[._-]/)
    .map((p) => p[0])
    .join('')
    .slice(0, 2)
    .toUpperCase();
  return (
    <Header
      background={{ color: 'background-front' }}
      pad={{ horizontal: 'medium', vertical: 'small' }}
      border={{ side: 'bottom', color: 'border-weak' }}
      style={{ position: 'sticky', top: 0, zIndex: 10 }}
    >
      <Box direction="row" align="center" gap="medium">
        <BrandMark />
        <Box border={{ side: 'left', color: 'border' }} pad={{ left: 'medium' }}>
          <Text weight="bold" color="text-strong" size="large">Framework Upgrader</Text>
          <Text size="xsmall" color="text-weak">HPE Private Cloud AI · AI Essentials</Text>
        </Box>
      </Box>
      <Box direction="row" gap="xsmall" data-tour="nav">
        {NAV.map(([k, l]) => (
          <Button key={k} plain onClick={() => setView(k)}>
            <Box pad={{ horizontal: 'small', vertical: 'xsmall' }} round="xsmall" direction="row" gap="xsmall" align="center"
              background={view === k ? 'background-contrast' : undefined} border={view === k ? { side: 'bottom', color: 'brand', size: 'medium' } : undefined}>
              <Text size="small" weight={view === k ? 'bold' : 'normal'}>{l}</Text>
              {k === 'approvals' && pending > 0 && <Box background="status-critical" round="full" pad={{ horizontal: '6px' }}><Text size="xsmall" style={{ color: '#fff' }}>{pending}</Text></Box>}
            </Box>
          </Button>
        ))}
      </Box>
      <Box direction="row" align="center" gap="small">
        <Box data-tour="tour-button">
          <Button icon={<CircleQuestion color="brand" />} label="Guided tour" onClick={onTour} tip="Show me around" a11yTitle="Guided tour" />
        </Box>
        {me && !me.canWrite && (
          <Tag value="Read-only" size="small" icon={<Lock size="small" />} />
        )}
        <Tip content={(me?.identities || []).join('\n') || 'unknown user'}>
          <Box direction="row" gap="small" align="center" data-tour="user">
            <Box align="end">
              <Text size="small" weight={500} color="text-strong">{me?.user || 'Unknown user'}</Text>
              <Text size="xsmall" color="text-weak">{me?.canWrite ? 'Can apply changes' : 'View only'}</Text>
            </Box>
            <Avatar background="brand" size="medium"><Text size="small" style={{ color: '#fff' }}>{initials}</Text></Avatar>
          </Box>
        </Tip>
      </Box>
    </Header>
  );
}
