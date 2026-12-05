/**
 * rAF-coalesced ScrollView Follow-End controller for Concile.
 * - Keeps viewport pinned to tail while `followingEnd` is true.
 * - Uses separate rAF slots for scroll-to-end vs jump-button updates so a queued jump update
 *   never silently drops an explicit `jumpToBottom()` / `scheduleScrollToEnd()` call.
 * - Uses a monotonically incremented token instead of a boolean flag so overlapping rAF callbacks
 *   never prematurely clear programmatic-scroll suppression.
 * - Disengages `followingEnd` immediately on wheel-up, touchstart, scrollbar pointerdown, or
 *   upward keyboard scrolling (`PageUp` / `ArrowUp` / `Home`).
 */
export class ScrollController {
  private followingEnd = true;
  private programmaticToken = 0;
  private pendingScrollRaf: number | null = null;
  private pendingJumpRaf: number | null = null;
  private innerClearRaf: number | null = null;
  private resizeObserver: ResizeObserver | null = null;
  private lastJumpVisible: boolean | null = null;

  constructor(
    private readonly canvas: HTMLElement,
    private readonly content: HTMLElement,
    private readonly jumpBtn: HTMLElement,
  ) {
    this.canvas.addEventListener('wheel', this.onWheel, { passive: true });
    this.canvas.addEventListener('scroll', this.onScroll, { passive: true });
    this.canvas.addEventListener('touchstart', this.onUserInteract, { passive: true });
    this.canvas.addEventListener('pointerdown', this.onPointerDown, { passive: true });
    this.canvas.addEventListener('keydown', this.onKeyDown, { passive: true });
    if (typeof ResizeObserver !== 'undefined') {
      this.resizeObserver = new ResizeObserver(() => {
        if (this.followingEnd) {
          this.scheduleScrollToEnd();
        } else {
          this.scheduleJumpUpdate();
        }
      });
      this.resizeObserver.observe(this.content);
      this.resizeObserver.observe(this.canvas);
    }
  }

  private distanceFromBottom(): number {
    return this.canvas.scrollHeight - this.canvas.scrollTop - this.canvas.clientHeight;
  }

  private disengageIfScrolledAway(): void {
    this.programmaticToken = 0;
    if (this.distanceFromBottom() > 36) {
      this.followingEnd = false;
      this.updateJumpButton();
    }
  }

  private onWheel = (e: WheelEvent): void => {
    if (e.deltaY < 0 && this.followingEnd && this.canvas.scrollHeight > this.canvas.clientHeight + 2) {
      this.followingEnd = false;
      this.programmaticToken = 0;
      this.updateJumpButton();
    }
  };

  private onUserInteract = (): void => {
    this.programmaticToken = 0;
  };

  private onPointerDown = (e: PointerEvent): void => {
    // Clicking the scrollbar track/thumb (outside clientWidth) disengages programmatic lock.
    const rect = this.canvas.getBoundingClientRect();
    if (e.clientX >= rect.left + this.canvas.clientWidth) {
      this.programmaticToken = 0;
    }
  };

  private onKeyDown = (e: KeyboardEvent): void => {
    const tgt = e.target as HTMLElement | null;
    if (
      tgt &&
      (tgt.tagName === 'INPUT' || tgt.tagName === 'TEXTAREA' || tgt.tagName === 'SELECT' || tgt.isContentEditable)
    ) {
      return;
    }
    if (e.key === 'PageUp' || e.key === 'ArrowUp' || e.key === 'Home') {
      this.followingEnd = false;
      this.programmaticToken = 0;
      this.scheduleJumpUpdate();
    } else if (e.key === 'End') {
      this.disengageIfScrolledAway();
    }
  };

  private onScroll = (): void => {
    if (this.programmaticToken > 0) return;
    const dist = this.distanceFromBottom();
    this.followingEnd = dist <= 36;
    this.updateJumpButton(dist);
  };

  isFollowing(): boolean {
    return this.followingEnd;
  }

  setFollowing(follow: boolean): void {
    this.followingEnd = follow;
  }

  updateJumpButton(knownDist?: number): void {
    const show = !this.followingEnd && (knownDist ?? this.distanceFromBottom()) > 48;
    if (this.lastJumpVisible !== show) {
      this.lastJumpVisible = show;
      this.jumpBtn.style.display = show ? 'inline-flex' : 'none';
    }
  }

  private scheduleJumpUpdate(): void {
    if (this.pendingJumpRaf !== null) return;
    this.pendingJumpRaf = window.requestAnimationFrame(() => {
      this.pendingJumpRaf = null;
      this.updateJumpButton();
    });
  }

  scheduleScrollToEnd(): void {
    if (!this.followingEnd) {
      this.scheduleJumpUpdate();
      return;
    }
    if (this.pendingScrollRaf !== null) return;
    this.pendingScrollRaf = window.requestAnimationFrame(() => {
      this.pendingScrollRaf = null;
      if (!this.followingEnd) {
        this.updateJumpButton();
        return;
      }
      const token = ++this.programmaticToken;
      this.canvas.scrollTop = this.canvas.scrollHeight;
      this.updateJumpButton(0);
      if (this.innerClearRaf !== null) {
        window.cancelAnimationFrame(this.innerClearRaf);
      }
      this.innerClearRaf = window.requestAnimationFrame(() => {
        this.innerClearRaf = null;
        if (this.programmaticToken === token) {
          this.programmaticToken = 0;
        }
      });
    });
  }

  jumpToBottom(): void {
    this.followingEnd = true;
    this.scheduleScrollToEnd();
  }

  dispose(): void {
    this.canvas.removeEventListener('wheel', this.onWheel);
    this.canvas.removeEventListener('scroll', this.onScroll);
    this.canvas.removeEventListener('touchstart', this.onUserInteract);
    this.canvas.removeEventListener('pointerdown', this.onPointerDown);
    this.canvas.removeEventListener('keydown', this.onKeyDown);
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    if (this.pendingScrollRaf !== null) {
      window.cancelAnimationFrame(this.pendingScrollRaf);
      this.pendingScrollRaf = null;
    }
    if (this.pendingJumpRaf !== null) {
      window.cancelAnimationFrame(this.pendingJumpRaf);
      this.pendingJumpRaf = null;
    }
    if (this.innerClearRaf !== null) {
      window.cancelAnimationFrame(this.innerClearRaf);
      this.innerClearRaf = null;
    }
  }
}
