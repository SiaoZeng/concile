/**
 * rAF-coalesced ScrollView Follow-End controller for Concile.
 * - Keeps viewport pinned to tail while `followingEnd` is true.
 * - Coalesces bursty ResizeObserver / append / streaming updates to <= 1 layout write per frame.
 * - Uses a monotonically incremented token instead of a boolean flag so overlapping rAF callbacks
 *   never prematurely clear programmatic-scroll suppression.
 * - User wheel-up or manual scroll-up immediately disengages `followingEnd`.
 */
export class ScrollController {
  private followingEnd = true;
  private programmaticToken = 0;
  private pendingRaf: number | null = null;
  private resizeObserver: ResizeObserver | null = null;
  private lastJumpVisible: boolean | null = null;

  constructor(
    private readonly canvas: HTMLElement,
    private readonly content: HTMLElement,
    private readonly jumpBtn: HTMLElement,
  ) {
    this.canvas.addEventListener('wheel', this.onWheel, { passive: true });
    this.canvas.addEventListener('scroll', this.onScroll, { passive: true });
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

  private onWheel = (e: WheelEvent): void => {
    if (e.deltaY < 0 && this.followingEnd) {
      this.followingEnd = false;
      this.updateJumpButton();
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
    if (this.pendingRaf !== null) return;
    this.pendingRaf = window.requestAnimationFrame(() => {
      this.pendingRaf = null;
      this.updateJumpButton();
    });
  }

  scheduleScrollToEnd(): void {
    if (!this.followingEnd) {
      this.scheduleJumpUpdate();
      return;
    }
    if (this.pendingRaf !== null) return;
    this.pendingRaf = window.requestAnimationFrame(() => {
      this.pendingRaf = null;
      if (!this.followingEnd) {
        this.updateJumpButton();
        return;
      }
      const token = ++this.programmaticToken;
      this.canvas.scrollTop = this.canvas.scrollHeight;
      this.updateJumpButton(0);
      window.requestAnimationFrame(() => {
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
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    if (this.pendingRaf !== null) {
      window.cancelAnimationFrame(this.pendingRaf);
      this.pendingRaf = null;
    }
  }
}
