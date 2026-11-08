import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import './styles/tokens.css';

const root = document.getElementById('root');
if (root === null) {
  throw new Error('Root element #root not found in document');
}

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>
);
