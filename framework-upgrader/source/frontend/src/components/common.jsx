import React, { useState } from 'react';
import { Box, Button, Text, Tip } from 'grommet';
import {
  StatusGoodSmall, StatusWarningSmall, StatusCriticalSmall, StatusUnknownSmall, Copy, Checkmark,
} from 'grommet-icons';

export const STATE = {
  ready: { color: 'status-ok', label: 'Ready', Icon: StatusGoodSmall },
  upgrading: { color: 'blue', label: 'Upgrading', Icon: StatusUnknownSmall },
  installing: { color: 'blue', label: 'Installing', Icon: StatusUnknownSmall },
  updating: { color: 'blue', label: 'Updating', Icon: StatusUnknownSmall },
  retry: { color: 'status-warning', label: 'Retrying', Icon: StatusWarningSmall },
  warning: { color: 'status-warning', label: 'Warning', Icon: StatusWarningSmall },
  error: { color: 'status-critical', label: 'Error', Icon: StatusCriticalSmall },
};

export function StateBadge({ state, size = 'small' }) {
  const s = STATE[state] || { color: 'status-unknown', label: state || 'unknown', Icon: StatusUnknownSmall };
  return (
    <Box direction="row" gap="xsmall" align="center">
      <s.Icon color={s.color} size={size} />
      <Text size={size === 'small' ? 'small' : 'medium'} weight={500}>{s.label}</Text>
    </Box>
  );
}

export function AppAvatar({ app, size = '40px' }) {
  if (app?.logo) {
    return (
      <Box width={size} height={size} flex={false} round="small" overflow="hidden" background="background-contrast">
        <img src={app.logo} alt="" style={{ width: '100%', height: '100%', objectFit: 'contain' }} />
      </Box>
    );
  }
  const letter = (app?.label || app?.chart || '?').slice(0, 1).toUpperCase();
  return (
    <Box width={size} height={size} flex={false} round="small" background="brand" align="center" justify="center">
      <Text weight="bold" color="text-strong" style={{ color: '#fff' }}>{letter}</Text>
    </Box>
  );
}

export function Stat({ label, value, sub, tour }) {
  return (
    <Box gap="xxsmall" pad={{ right: 'medium' }} flex={false} data-tour={tour}>
      <Text size="xsmall" color="text-weak" style={{ textTransform: 'uppercase', letterSpacing: '0.06em' }}>{label}</Text>
      <Text size="large" weight={600} color="text-strong">{value || '–'}</Text>
      {sub && <Text size="xsmall" color="text-weak">{sub}</Text>}
    </Box>
  );
}

export function CodeBlock({ children, height = 'medium', dark = false, wrap = false }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(children || '');
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      /* clipboard blocked */
    }
  };
  return (
    <Box
      round="small"
      background={dark ? { color: '#1d1d1f', dark: true } : 'background-contrast'}
      pad="small"
      style={{ position: 'relative' }}
    >
      <Box style={{ position: 'absolute', right: 6, top: 6 }}>
        <Tip content={copied ? 'Copied' : 'Copy'}>
          <Button icon={copied ? <Checkmark size="small" /> : <Copy size="small" />} onClick={copy} a11yTitle="Copy" />
        </Tip>
      </Box>
      <Box height={{ max: height }} overflow="auto">
        <pre style={{
          margin: 0, fontFamily: "'JetBrains Mono', Menlo, Consolas, monospace", fontSize: 12.5,
          lineHeight: 1.5, whiteSpace: wrap ? 'pre-wrap' : 'pre', wordBreak: wrap ? 'break-word' : undefined,
          paddingRight: 36, color: dark ? '#e8e8e8' : undefined,
        }}
        >
          {children || ' '}
        </pre>
      </Box>
    </Box>
  );
}

export function SectionTitle({ step, title, subtitle }) {
  return (
    <Box direction="row" gap="small" align="center" margin={{ bottom: 'small' }}>
      {step && (
        <Box width="28px" height="28px" round="full" background="brand" align="center" justify="center" flex={false}>
          <Text size="small" weight="bold" style={{ color: '#fff' }}>{step}</Text>
        </Box>
      )}
      <Box>
        <Text size="large" weight={600} color="text-strong">{title}</Text>
        {subtitle && <Text size="small" color="text-weak">{subtitle}</Text>}
      </Box>
    </Box>
  );
}

export const fmtTime = (s) => {
  if (!s) return '–';
  const d = new Date(s);
  return Number.isNaN(d.getTime()) ? s : d.toLocaleString();
};
