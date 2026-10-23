import {PlatformLogo} from './PlatformLogo'
import {ThemeSwitch} from './ThemeSwitch'

export function HeaderBar(){return <header className="header-bar"><div className="brand-block"><div className="brand-mark"><PlatformLogo/></div><div className="brand-name">分布式算电协同平台</div></div><div className="header-spacer"/><ThemeSwitch/></header>}
