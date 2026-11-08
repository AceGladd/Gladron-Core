import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { App } from './App';

describe('App', () => {
  it('renders Gladron Core heading', () => {
    render(<App />);
    const heading = screen.getByRole('heading', { level: 1, name: 'Gladron Core' });
    expect(heading).toBeInTheDocument();
  });
});
