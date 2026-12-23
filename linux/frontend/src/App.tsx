import { lazy, Suspense, useEffect, useState } from 'react'
import {usePortalStore} from './usePortalStore'
import './components/centers.css'
import {useBuildRefresh} from './useBuildRefresh'
import { SceneBoundary } from './components/SceneBoundary'
import { MonitorUp } from 'lucide-react'
import { AppNav } from './components/AppNav'
import { CommandBar } from './components/CommandBar'
import { HeaderBar } from './components/HeaderBar'
import { ProvinceBottomPanel, ProvinceLeftPanel, ProvinceRightPanel } from './components/ProvincePanels'
import { SpatialScopeStatusBar } from './components/SpatialScopeStatusBar'
import { StatusBar } from './components/StatusBar'
import { Toast } from './components/Toast'
import { ViewportChrome } from './components/ViewportChrome'
import { ROOM } from './domain'
import {loadEnergyScene,loadAmapScene,loadBimScene,loadLayoutScene,loadProvinceScene} from './scene/loadScenes'
import { useDesignerStore } from './useDesignerStore'
import { useVisualTheme } from './useVisualTheme'
import './scene/campus-atlas.css'
import './scene/energy-map.css'
import { ProvincePriceMap } from './scene/ProvincePriceMap'

const CenterWorkspace=lazy(()=>import('./components/CenterWorkspace').then(m=>({default:m.CenterWorkspace})))
const ChinaMapViewport=lazy(()=>loadEnergyScene().then(m=>({default:m.ChinaMapViewport})))
const AmapCampusViewport=lazy(()=>loadAmapScene().then(m=>({default:m.AmapCampusViewport})))
const CampusViewport=lazy(()=>loadBimScene().then(m=>({default:m.CampusViewport})))
const DataCenterViewport=lazy(()=>loadLayoutScene().then(m=>({default:m.DataCenterViewport})))
const ProvinceMapViewport=lazy(()=>loadProvinceScene().then(m=>({default:m.ProvinceMapViewport})))
const AssetLibrary=lazy(()=>import('./components/AssetLibrary').then(m=>({default:m.AssetLibrary})))
const Inspector=lazy(()=>import('./components/Inspector').then(m=>({default:m.Inspector})))
const BottomPanel=lazy(()=>import('./components/BottomPanel').then(m=>({default:m.BottomPanel})))

function App() {
  useBuildRefresh()
  const center=usePortalStore(s=>s.center)
  const navExpanded=usePortalStore(s=>s.navExpanded)
  useEffect(()=>{if(center==='simulation')useDesignerStore.getState().setTwinMode('operate')},[center])
  const theme = useVisualTheme(s => s.theme)
  useEffect(() => {
    const syncTheme = (event: MessageEvent) => {
      if (event.origin !== location.origin || event.source !== parent || event.data?.type !== 'heli-theme') return
      const next = event.data.theme
      if (next === 'light' || next === 'dark') useVisualTheme.getState().setTheme(next)
    }
    window.addEventListener('message', syncTheme)
    return () => window.removeEventListener('message', syncTheme)
  }, [])
  const [isNarrow, setIsNarrow] = useState(() => window.matchMedia('(max-width: 639px)').matches)
  const sceneScope = useDesignerStore((state) => state.sceneScope)
  const campusPresentation = useDesignerStore(s=>s.campusPresentation)
  const mountedScope = sceneScope
  const [visited, setVisited] = useState(() => new Set([sceneScope]))
  const [campusVisited,setCampusVisited]=useState(()=>new Set<string>(sceneScope==='campus'?[campusPresentation]:sceneScope==='room'?['model']:[]))
  const rotate = useDesignerStore((state) => state.rotateSelected)
  const remove = useDesignerStore((state) => state.removeSelected)
  const duplicate = useDesignerStore((state) => state.duplicateSelected)
  const undo = useDesignerStore((state) => state.undo)
  const redo = useDesignerStore((state) => state.redo)
  const placementPreview = useDesignerStore((state) => state.placementPreview)
  const rotatePlacementPreview = useDesignerStore((state) => state.rotatePlacementPreview)
  const cancelPlacement = useDesignerStore((state) => state.cancelPlacement)
  const nudgeSelected = useDesignerStore((state) => state.nudgeSelected)

  useEffect(() => {
    const media = window.matchMedia('(max-width: 639px)')
    const update = () => setIsNarrow(media.matches)
    update()
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [])

  // Mount a scene on first visit and keep its camera/state across navigation.
  useEffect(() => {
    setVisited((current) => current.has(sceneScope) ? current : new Set([...current, sceneScope]))
    const presentation=sceneScope==='campus'?campusPresentation:sceneScope==='room'?'model':null
    if(presentation)setCampusVisited(current=>current.has(presentation)?current:new Set([...current,presentation]))
  }, [sceneScope,campusPresentation])

  useEffect(() => {
    if (isNarrow || sceneScope !== 'layout'||center!=='assets'&&center!=='simulation') return
    const onKeyDown = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement | null
      if (target?.matches('input, textarea, select, [contenteditable="true"]')) return
      if (event.key === 'Escape' && placementPreview) {
        event.preventDefault()
        cancelPlacement()
        return
      }
      if (event.key.toLowerCase() === 'r') {
        event.preventDefault()
        placementPreview ? rotatePlacementPreview() : rotate()
      }
      if (!placementPreview && ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key)) {
        event.preventDefault()
        const step = event.shiftKey ? ROOM.tile : ROOM.grid
        if (event.key === 'ArrowLeft') nudgeSelected(-step, 0)
        if (event.key === 'ArrowRight') nudgeSelected(step, 0)
        if (event.key === 'ArrowUp') nudgeSelected(0, -step)
        if (event.key === 'ArrowDown') nudgeSelected(0, step)
      }
      if (event.key === 'Delete' || event.key === 'Backspace') {
        event.preventDefault()
        remove()
      }
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'd') {
        event.preventDefault()
        duplicate()
      }
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'z') {
        event.preventDefault()
        event.shiftKey ? redo() : undo()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [cancelPlacement, duplicate, isNarrow, nudgeSelected, placementPreview, redo, remove, rotate, rotatePlacementPreview, sceneScope, center, undo])

  if (isNarrow) {
    return (
      <div className="mobile-guard" role="status">
        <div className="mobile-guard-icon"><MonitorUp size={28} /></div>
        <strong>请使用桌面端打开设计器</strong>
        <span>三维机房搭建需要宽屏、鼠标或触控板。当前窄屏仅提供使用说明，完整编辑请使用宽度至少 1024px 的屏幕。</span>
      </div>
    )
  }

  // The energy page is a focused business view. Keep only the map and the
  // cross-page switcher; the designer chrome belongs to the other workspaces.
  const standaloneEnergy = sceneScope === 'china' && (location.pathname === '/' || /\/energy(?:-embed)?\/?$/.test(location.pathname))
  if (standaloneEnergy) {
    return (
      <div data-theme={theme} className="standalone-energy-shell">
        <nav className="standalone-energy-nav" aria-label="业务模块切换">
          <a className="standalone-energy-brand" href="/energy">能源工作台</a>
          <span className="standalone-energy-divider" />
          <a className="standalone-energy-link is-active" href="/energy">全球能源网</a>
          <a className="standalone-energy-link" href="/catalog">代理购电</a>
          <a className="standalone-energy-link" href="/green">绿证绿电</a>
          <span className="standalone-energy-spacer" />
          <button type="button" className="standalone-energy-theme" onClick={()=>useVisualTheme.getState().setTheme(theme==='dark'?'light':'dark')}>{theme==='dark'?'切换浅色':'切换深色'}</button>
        </nav>
        <main className="standalone-energy-main">
          <section className="standalone-energy-map">
            <SceneBoundary fallback={<ProvincePriceMap />}><Suspense fallback={<div className="scene-module-loading">正在准备能源地图…</div>}><ChinaMapViewport /></Suspense></SceneBoundary>
          </section>
        </main>
        <Toast />
      </div>
    )
  }

  if(center!=='assets'&&center!=='simulation')return <div data-nav-expanded={navExpanded} data-theme={theme} className="app-shell platform-shell"><HeaderBar/><div className="app-content"><AppNav/><Suspense fallback={<div className="scene-module-loading">加载业务中心…</div>}><CenterWorkspace/></Suspense></div></div>
  return (
    <div data-nav-expanded={navExpanded} data-theme={theme} className={`app-shell platform-shell ${sceneScope === 'china' ? 'is-energy-workspace' : ''} ${sceneScope === 'campus' || sceneScope === 'room' ? 'is-bim-workspace' : ''}`}>
      <HeaderBar />
      <div className="app-content">
        <AppNav />
        <main className="workspace">
          <CommandBar />
          <div className={`designer-grid ${mountedScope === 'china' ? 'is-global-map' : ''} ${mountedScope ? '' : 'is-switching'}`}>
            {mountedScope === 'province' && <ProvinceLeftPanel />}
            {mountedScope === 'layout' && <Suspense fallback={null}><AssetLibrary /></Suspense>}
            <section className="viewport-shell">
              <div className="viewport-scene-stack">
                <div className={`viewport-scene-pane ${mountedScope === 'china' ? 'is-active' : ''}`}><SceneBoundary><Suspense fallback={<div className="scene-module-loading" role="status">正在准备能源地图…</div>}>{(visited.has('china') || mountedScope==='china') && <ChinaMapViewport />}</Suspense></SceneBoundary></div>
                <div className={`viewport-scene-pane ${mountedScope === 'province' ? 'is-active' : ''}`}><SceneBoundary><Suspense fallback={<div className="scene-module-loading" role="status">正在准备省域场景…</div>}>{(visited.has('province') || mountedScope==='province') && <ProvinceMapViewport />}</Suspense></SceneBoundary></div>
                <div className={`viewport-scene-pane ${mountedScope==='campus'&&campusPresentation==='map'?'is-active':''}`}><SceneBoundary><Suspense fallback={<div className="scene-module-loading" role="status">正在准备园区场景…</div>}>{(campusVisited.has('map') || mountedScope==='campus' && campusPresentation==='map')&&<AmapCampusViewport/>}</Suspense></SceneBoundary></div>
                <div className={`viewport-scene-pane ${mountedScope==='room'||mountedScope==='campus'&&campusPresentation==='model'?'is-active':''}`}><SceneBoundary><Suspense fallback={<div className="scene-module-loading" role="status">正在准备三维模型…</div>}>{(campusVisited.has('model') || mountedScope==='room' || mountedScope==='campus' && campusPresentation==='model')&&<CampusViewport active={mountedScope==='room'||mountedScope==='campus'&&campusPresentation==='model'}/>}</Suspense></SceneBoundary></div>
                <div className={`viewport-scene-pane ${mountedScope === 'layout' ? 'is-active' : ''}`}><SceneBoundary><Suspense fallback={<div className="scene-module-loading" role="status">正在准备布局编辑器…</div>}>{(visited.has('layout') || mountedScope==='layout') && <DataCenterViewport />}</Suspense></SceneBoundary></div>
              </div>
              {mountedScope === 'layout' && <ViewportChrome />}
              {!mountedScope && <div className="scene-switching-state">切换场景…</div>}
            </section>
            {mountedScope === 'province' && <ProvinceRightPanel />}
            {mountedScope === 'layout' && <Suspense fallback={null}><Inspector /></Suspense>}
            {mountedScope === 'province' && <ProvinceBottomPanel />}
            {mountedScope === 'layout' && <Suspense fallback={null}><BottomPanel /></Suspense>}
          </div>
          {sceneScope === 'layout' ? <StatusBar /> : sceneScope === 'campus' || sceneScope === 'room' ? null : sceneScope === 'china' ? null : <SpatialScopeStatusBar />}
        </main>
      </div>
      <Toast />
    </div>
  )
}

export default App
