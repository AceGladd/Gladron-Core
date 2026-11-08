/**
 * Custom virtualization hook computing slice indices and scroll offsets without external dependencies.
 */

import { useCallback, useEffect, useState, type RefObject, type UIEvent } from "react";

export interface UseVirtualListOptions {
  count: number;
  itemHeight?: number;
  overscan?: number;
  containerRef: RefObject<HTMLElement | null>;
}

export interface UseVirtualListResult {
  startIndex: number;
  endIndex: number;
  offsetTop: number;
  totalHeight: number;
  onScroll: (e: UIEvent<HTMLElement>) => void;
}

export function useVirtualList({
  count,
  itemHeight = 20,
  overscan = 5,
  containerRef,
}: UseVirtualListOptions): UseVirtualListResult {
  const [scrollTop, setScrollTop] = useState<number>(0);
  const [clientHeight, setClientHeight] = useState<number>(400);

  // ResizeObserver with graceful fallback for environments where it is undefined (e.g. jsdom)
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    const updateHeight = (): void => {
      if (el.clientHeight > 0) {
        setClientHeight((prev) => (prev !== el.clientHeight ? el.clientHeight : prev));
      }
    };
    updateHeight();

    if (typeof ResizeObserver !== "undefined") {
      const ro = new ResizeObserver((entries) => {
        for (const entry of entries) {
          const h = entry.contentRect.height;
          if (h > 0) {
            setClientHeight((prev) => (prev !== h ? h : prev));
          } else if (el.clientHeight > 0) {
            setClientHeight((prev) => (prev !== el.clientHeight ? el.clientHeight : prev));
          }
        }
      });
      ro.observe(el);
      return () => {
        ro.disconnect();
      };
    }
    return undefined;
  }, [containerRef]);

  // Synchronize scroll events directly from the container element
  useEffect(() => {
    const el = containerRef.current;
    if (!el) return;

    const handleNativeScroll = (): void => {
      setScrollTop((prev) => (prev !== el.scrollTop ? el.scrollTop : prev));
    };

    el.addEventListener("scroll", handleNativeScroll, { passive: true });
    return () => {
      el.removeEventListener("scroll", handleNativeScroll);
    };
  }, [containerRef]);

  const onScroll = useCallback((e: UIEvent<HTMLElement>): void => {
    const next = e.currentTarget.scrollTop;
    setScrollTop((prev) => (prev !== next ? next : prev));
  }, []);

  const totalHeight = count * itemHeight;
  const effectiveHeight = clientHeight > 0 ? clientHeight : 400;
  const visibleCount = Math.ceil(effectiveHeight / itemHeight);

  const rawStart = Math.floor(scrollTop / itemHeight);
  const startIndex = Math.max(0, rawStart - overscan);
  const endIndex = Math.min(count, rawStart + visibleCount + overscan);
  const offsetTop = startIndex * itemHeight;

  return {
    startIndex,
    endIndex,
    offsetTop,
    totalHeight,
    onScroll,
  };
}
