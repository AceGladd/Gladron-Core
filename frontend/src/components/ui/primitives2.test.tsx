import { useState } from 'react';
import type { ReactElement } from 'react';
import { render, screen, fireEvent, cleanup, act } from '@testing-library/react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import {
  Modal,
  Tabs,
  Table,
  CommandPalette,
} from './primitives2';
import type { CommandItem, TabItem } from './primitives2';

beforeAll(() => {
  if (typeof HTMLDialogElement !== 'undefined') {
    HTMLDialogElement.prototype.showModal = function (this: HTMLDialogElement) {
      this.setAttribute('open', '');
    };
    HTMLDialogElement.prototype.close = function (this: HTMLDialogElement) {
      this.removeAttribute('open');
    };
  }
});

afterEach(() => {
  cleanup();
  document.body.style.overflow = '';
});

/* ==========================================================================
   MODAL TESTS
   ========================================================================== */

describe('Modal', () => {
  function ModalTestWrapper(): ReactElement {
    const [open, setOpen] = useState(false);
    return (
      <div>
        <button
          type="button"
          data-testid="open-modal-btn"
          onClick={() => setOpen(true)}
        >
          Open Modal
        </button>
        <Modal
          open={open}
          title="Project Settings"
          onClose={() => setOpen(false)}
          footer={
            <button type="button" onClick={() => setOpen(false)}>
              Save
            </button>
          }
        >
          <p>Modal body content</p>
        </Modal>
      </div>
    );
  }

  it('handles open, close, Escape, backdrop click, and focus return', () => {
    render(<ModalTestWrapper />);

    const openBtn = screen.getByTestId('open-modal-btn');
    openBtn.focus();
    expect(document.activeElement).toBe(openBtn);

    // 1. Open modal
    fireEvent.click(openBtn);
    const dialog = screen.getByRole('dialog', { hidden: true });
    expect(dialog).toBeInTheDocument();
    expect(dialog).toHaveAttribute('open');
    expect(screen.getByText('Project Settings')).toBeInTheDocument();
    expect(screen.getByText('Modal body content')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Save' })).toBeInTheDocument();

    // Body scroll locked
    expect(document.body.style.overflow).toBe('hidden');

    // aria-labelledby references title
    const heading = screen.getByRole('heading', { level: 2, name: 'Project Settings' });
    expect(dialog).toHaveAttribute('aria-labelledby', heading.id);

    // 2. Escape key closes dialog
    fireEvent.keyDown(dialog, { key: 'Escape' });
    expect(dialog).not.toHaveAttribute('open');
    expect(document.body.style.overflow).toBe('');
    expect(document.activeElement).toBe(openBtn);

    // 3. Open again and test backdrop click
    fireEvent.click(openBtn);
    expect(dialog).toHaveAttribute('open');

    // Clicking directly on dialog (backdrop) closes it
    fireEvent.click(dialog);
    expect(dialog).not.toHaveAttribute('open');
    expect(document.activeElement).toBe(openBtn);
  });
});

/* ==========================================================================
   TABS TESTS
   ========================================================================== */

describe('Tabs', () => {
  const sampleTabs: TabItem[] = [
    { id: 'overview', label: 'Overview', badge: 3 },
    { id: 'specs', label: 'Specifications' },
    { id: 'telemetry', label: 'Telemetry', badge: 'Live' },
  ];

  function TabsTestWrapper(): ReactElement {
    const [activeTab, setActiveTab] = useState('overview');
    return (
      <Tabs tabs={sampleTabs} activeId={activeTab} onChange={setActiveTab}>
        <div>Active content for: {activeTab}</div>
      </Tabs>
    );
  }

  it('renders WAI-ARIA tablist pattern and supports keyboard navigation', () => {
    render(<TabsTestWrapper />);

    const tablist = screen.getByRole('tablist');
    expect(tablist).toBeInTheDocument();

    const tabs = screen.getAllByRole('tab');
    expect(tabs).toHaveLength(3);

    // Overview tab is active
    const overviewTab = tabs[0]!;
    const specsTab = tabs[1]!;
    const telemetryTab = tabs[2]!;

    expect(overviewTab).toHaveAttribute('aria-selected', 'true');
    expect(overviewTab).toHaveAttribute('tabIndex', '0');
    expect(overviewTab).toHaveAttribute('aria-controls', 'tabpanel-overview');

    expect(specsTab).toHaveAttribute('aria-selected', 'false');
    expect(specsTab).toHaveAttribute('tabIndex', '-1');

    // Tabpanel
    const tabpanel = screen.getByRole('tabpanel');
    expect(tabpanel).toHaveAttribute('id', 'tabpanel-overview');
    expect(tabpanel).toHaveAttribute('aria-labelledby', 'tab-overview');
    expect(screen.getByText('Active content for: overview')).toBeInTheDocument();

    // Keyboard navigation: ArrowRight
    overviewTab.focus();
    fireEvent.keyDown(overviewTab, { key: 'ArrowRight' });
    expect(document.activeElement).toBe(specsTab);

    // Enter activates focused tab
    fireEvent.keyDown(specsTab, { key: 'Enter' });
    expect(specsTab).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('Active content for: specs')).toBeInTheDocument();

    // ArrowRight to telemetry
    fireEvent.keyDown(specsTab, { key: 'ArrowRight' });
    expect(document.activeElement).toBe(telemetryTab);

    // ArrowRight wraps around to first tab (overview)
    fireEvent.keyDown(telemetryTab, { key: 'ArrowRight' });
    expect(document.activeElement).toBe(overviewTab);

    // ArrowLeft wraps around to last tab (telemetry)
    fireEvent.keyDown(overviewTab, { key: 'ArrowLeft' });
    expect(document.activeElement).toBe(telemetryTab);

    // Home key jumps to first tab
    fireEvent.keyDown(telemetryTab, { key: 'Home' });
    expect(document.activeElement).toBe(overviewTab);

    // End key jumps to last tab
    fireEvent.keyDown(overviewTab, { key: 'End' });
    expect(document.activeElement).toBe(telemetryTab);

    // Space activates focused tab
    fireEvent.keyDown(telemetryTab, { key: ' ' });
    expect(telemetryTab).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByText('Active content for: telemetry')).toBeInTheDocument();
  });
});

/* ==========================================================================
   TABLE TESTS
   ========================================================================== */

interface SampleRow {
  id: string;
  name: string;
  status: string;
}

describe('Table', () => {
  const columns = [
    { key: 'name', header: 'Module Name', render: (r: SampleRow) => r.name },
    { key: 'status', header: 'Gate Status', render: (r: SampleRow) => r.status },
  ];

  const sampleRows: SampleRow[] = [
    { id: 'm1', name: 'M1. Core', status: 'PASS' },
    { id: 'm2', name: 'M2. Runner', status: 'WORKING' },
  ];

  it('renders caption, sticky headers, rows, and supports row activation', () => {
    const onRowClick = vi.fn();
    render(
      <Table<SampleRow>
        columns={columns}
        rows={sampleRows}
        rowKey={(r) => r.id}
        onRowClick={onRowClick}
        caption="Active Project Modules"
        empty="No modules recorded"
      />
    );

    // Caption is visually hidden via sr-only
    const caption = screen.getByText('Active Project Modules');
    expect(caption).toHaveClass('sr-only');

    // Headers
    expect(screen.getByText('Module Name')).toBeInTheDocument();
    expect(screen.getByText('Gate Status')).toBeInTheDocument();

    // Rows
    expect(screen.getByText('M1. Core')).toBeInTheDocument();
    expect(screen.getByText('M2. Runner')).toBeInTheDocument();

    // Keyboard-activatable row with Enter
    const rowButtons = screen.getAllByRole('button');
    const firstRow = rowButtons[0]!;
    expect(firstRow).toHaveAttribute('tabIndex', '0');

    fireEvent.click(firstRow);
    expect(onRowClick).toHaveBeenCalledWith(sampleRows[0]);

    fireEvent.keyDown(firstRow, { key: 'Enter' });
    expect(onRowClick).toHaveBeenCalledTimes(2);
  });

  it('renders empty state when rows array is empty', () => {
    render(
      <Table<SampleRow>
        columns={columns}
        rows={[]}
        rowKey={(r) => r.id}
        caption="Empty Table"
        empty={<div>Custom Empty Message</div>}
      />
    );

    expect(screen.getByText('Custom Empty Message')).toBeInTheDocument();
  });
});

/* ==========================================================================
   COMMAND PALETTE TESTS
   ========================================================================== */

describe('CommandPalette', () => {
  const commands: CommandItem[] = [
    {
      id: 'cmd-build',
      title: 'Run Build Pipeline',
      hint: 'Ctrl+B',
      keywords: ['compile', 'bundle', 'tsc'],
      run: vi.fn(),
    },
    {
      id: 'cmd-test',
      title: 'Run Test Suite',
      hint: 'Ctrl+T',
      keywords: ['vitest', 'pytest'],
      run: vi.fn(),
    },
    {
      id: 'cmd-deploy',
      title: 'Deploy to Staging',
      keywords: ['release', 'publish'],
      run: vi.fn(),
    },
  ];

  it('handles Ctrl+K open, subsequence filter, arrow navigation, Enter execution, and Escape', () => {
    render(
      <div>
        <button type="button" data-testid="trigger-btn">
          Opener
        </button>
        <CommandPalette commands={commands} />
      </div>
    );

    const triggerBtn = screen.getByTestId('trigger-btn');
    triggerBtn.focus();
    expect(document.activeElement).toBe(triggerBtn);

    // 1. Open with Ctrl+K
    act(() => {
      fireEvent.keyDown(window, { key: 'k', ctrlKey: true });
    });

    const dialog = screen.getByRole('dialog', { hidden: true });
    expect(dialog).toHaveAttribute('open');

    const input = screen.getByRole('combobox');
    expect(input).toBeInTheDocument();

    // All commands initially listed
    expect(screen.getByText('Run Build Pipeline')).toBeInTheDocument();
    expect(screen.getByText('Run Test Suite')).toBeInTheDocument();
    expect(screen.getByText('Deploy to Staging')).toBeInTheDocument();

    // 2. Subsequence filter: "bld" matches "Run Build Pipeline"
    fireEvent.change(input, { target: { value: 'bld' } });
    expect(screen.getByText('Run Build Pipeline')).toBeInTheDocument();
    expect(screen.queryByText('Deploy to Staging')).toBeNull();

    // Filter by keyword: "vit" matches "vitest" in Run Test Suite
    fireEvent.change(input, { target: { value: 'vit' } });
    expect(screen.getByText('Run Test Suite')).toBeInTheDocument();
    expect(screen.queryByText('Run Build Pipeline')).toBeNull();

    // 3. No-match state
    fireEvent.change(input, { target: { value: 'xyz123nonexistent' } });
    expect(screen.getByText('No matching command')).toBeInTheDocument();

    // 4. Reset query, navigate with arrows and execute with Enter
    fireEvent.change(input, { target: { value: '' } });
    expect(screen.getByText('Run Build Pipeline')).toBeInTheDocument();

    // Down arrow moves active to second option (Run Test Suite)
    fireEvent.keyDown(input, { key: 'ArrowDown' });
    expect(input).toHaveAttribute('aria-activedescendant', 'command-opt-cmd-test');

    // Enter executes command and closes palette
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(commands[1]?.run).toHaveBeenCalledTimes(1);
    expect(dialog).not.toHaveAttribute('open');

    // 5. Open again and close with Escape
    act(() => {
      fireEvent.keyDown(window, { key: 'k', metaKey: true });
    });
    expect(dialog).toHaveAttribute('open');
    fireEvent.keyDown(input, { key: 'Escape' });
    expect(dialog).not.toHaveAttribute('open');
  });

  it('removes window keydown listener on unmount', () => {
    const removeSpy = vi.spyOn(window, 'removeEventListener');
    const { unmount } = render(<CommandPalette commands={commands} />);

    unmount();
    expect(removeSpy).toHaveBeenCalledWith('keydown', expect.any(Function));
    removeSpy.mockRestore();
  });
});
