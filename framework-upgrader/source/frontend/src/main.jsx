import React from 'react';
import { createRoot } from 'react-dom/client';
import { Grommet } from 'grommet';
import { hpe } from 'grommet-theme-hpe';
import { deepMerge } from 'grommet/utils';
import App from './App.jsx';

// Fall back to system fonts when HPE's web fonts are not reachable (air-gapped clusters).
const theme = deepMerge(hpe, {
  global: { font: { family: "'Metric', 'Segoe UI', Arial, sans-serif" } },
});

createRoot(document.getElementById('root')).render(
  <React.StrictMode>
    <Grommet theme={theme} full themeMode="light">
      <App />
    </Grommet>
  </React.StrictMode>,
);
