import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import DynamicIsland from '@/components/feedback/DynamicIsland.vue'
import { createIslandQueue } from '@/components/feedback/islandQueue'

let wrapper: VueWrapper | undefined
let queue: ReturnType<typeof createIslandQueue>
function pointer(target: EventTarget, name: string, x: number, y=20) {
  const event = new Event(name,{bubbles:true,cancelable:true})
  Object.assign(event,{pointerId:1,isPrimary:true,button:0,clientX:x,clientY:y})
  target.dispatchEvent(event)
  return event
}
async function setup() {
  queue=createIslandQueue()
  wrapper=mount(DynamicIsland,{props:{queue,persistent:true},attachTo:document.body})
  await nextTick()
  const anchor=document.querySelector<HTMLElement>('.island-anchor')!
  const surface=document.querySelector<HTMLElement>('.dynamic-island')!
  vi.spyOn(anchor,'getBoundingClientRect').mockReturnValue({width:800} as DOMRect)
  Object.defineProperty(surface,'offsetWidth',{configurable:true,value:284})
  const button=document.querySelector<HTMLButtonElement>('.island-expand')!
  window.dispatchEvent(new Event('resize'))
  return {anchor,surface,button}
}
beforeEach(()=>{localStorage.clear();vi.useFakeTimers()})
afterEach(()=>{wrapper?.unmount();queue?.dispose();wrapper=undefined;vi.useRealTimers();vi.restoreAllMocks();document.body.innerHTML=''})
describe('Island horizontal positioning',()=>{
  it('drags horizontally immediately without requiring a hold',async()=>{
    const {button,surface}=await setup()
    pointer(button,'pointerdown',200)
    pointer(window,'pointermove',290)
    pointer(window,'pointerup',290)
    button.dispatchEvent(new MouseEvent('click',{bubbles:true,detail:1}));await nextTick()
    expect(surface.style.getPropertyValue('--island-offset')).toBe('90px')
    expect(button.getAttribute('aria-expanded')).toBe('false')
    expect(Number(localStorage.getItem('mh.island-position'))).toBeGreaterThan(0)
  })
  it('teleports the persistent island and preserves ordinary click toggles',async()=>{
    const {anchor,button}=await setup()
    expect(anchor.parentElement).toBe(document.body)
    pointer(button,'pointerdown',200);vi.advanceTimersByTime(180);pointer(window,'pointerup',200)
    button.dispatchEvent(new MouseEvent('click',{bubbles:true,detail:1}));await nextTick()
    expect(button.getAttribute('aria-expanded')).toBe('true')
    expect(localStorage.getItem('mh.island-position')).toBeNull()
  })
  it('moves only horizontally after holding and suppresses the release click',async()=>{
    const {button,surface}=await setup()
    pointer(button,'pointerdown',200);vi.advanceTimersByTime(401)
    const move=pointer(window,'pointermove',290,95)
    expect(move.defaultPrevented).toBe(true)
    pointer(window,'pointerup',290,95)
    button.dispatchEvent(new MouseEvent('click',{bubbles:true,detail:1}));await nextTick()
    expect(surface.style.getPropertyValue('--island-offset')).toBe('90px')
    expect(button.getAttribute('aria-expanded')).toBe('false')
    expect(Number(localStorage.getItem('mh.island-position'))).toBeGreaterThan(0)
  })
  it('cancels the hold when a scroll starts before the threshold',async()=>{
    const {button,surface}=await setup()
    pointer(button,'pointerdown',200);vi.advanceTimersByTime(100);pointer(window,'pointermove',201,60)
    vi.advanceTimersByTime(500);pointer(window,'pointermove',300,80);pointer(window,'pointerup',300,80)
    expect(surface.style.getPropertyValue('--island-offset')).toBe('0px')
    expect(localStorage.getItem('mh.island-position')).toBeNull()
  })
  it('clamps both edges and retains the normalized position after resize',async()=>{
    const {button,surface,anchor}=await setup()
    pointer(button,'pointerdown',200);vi.advanceTimersByTime(401);pointer(window,'pointermove',5000);pointer(window,'pointerup',5000)
    expect(surface.style.getPropertyValue('--island-offset')).toBe('246px')
    expect(localStorage.getItem('mh.island-position')).toBe('1')
    vi.mocked(anchor.getBoundingClientRect).mockReturnValue({width:390} as DOMRect)
    window.dispatchEvent(new Event('resize'))
    expect(surface.style.getPropertyValue('--island-offset')).toBe('41px')
  })
  it('cleans up an armed hold on unmount and tolerates invalid stored data',async()=>{
    localStorage.setItem('mh.island-position','"invalid"')
    const {button,surface}=await setup()
    expect(surface.style.getPropertyValue('--island-offset')).toBe('0px')
    pointer(button,'pointerdown',200);wrapper?.unmount();wrapper=undefined
    vi.advanceTimersByTime(1000);pointer(window,'pointermove',400);pointer(window,'pointerup',400)
    expect(localStorage.getItem('mh.island-position')).toBe('"invalid"')
  })
})
