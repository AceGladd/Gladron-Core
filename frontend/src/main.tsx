import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import { installGlobalUiFlightListeners, logUiEvent } from './api/uiLogger';
import './styles/tokens.css';

installGlobalUiFlightListeners();
logUiEvent({
  category: 'lifecycle',
  level: 'INFO',
  component: 'Bootstrap',
  message: 'Frontend bootstrap initialized',
});

const root = document.getElementById('root');
if (root === null) {
  throw new Error('Root element #root not found in document');
}

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>
);
