# -*- coding: utf-8 -*-
import client.extraClientApi as clientApi
from config import CLIENT_PORT, ExecListener

Game = clientApi.GetEngineCompFactory().CreateGame(clientApi.GetLevelId())

class ClientSystem(clientApi.GetClientSystemCls()):

    def __init__(self, namespace, systemName):
        super(ClientSystem, self).__init__(namespace, systemName)
        EN, ESN = clientApi.GetEngineNamespace(), clientApi.GetEngineSystemName()
        self.ListenForEvent(EN, ESN, 'OnKeyPressInGame', self, self.OnKeyPress)
        self._srv = ExecListener(CLIENT_PORT, 'DB-Client', globals())

    def OnKeyPress(self, args):
        if args['screenName']=='hud_screen'and args['isDown']=='1':
            key = args['key']
            if key=='49':# 数字1
                self.NotifyToServer('SetCommand', {'command': ('gamemode %d @s' % (not Game.GetPlayerGameType(clientApi.GetLocalPlayerId())),)})
            elif key=='50':# 数字2
                self.NotifyToServer('SetCommand', {'command': ('cleanroom', 'time set noon', 'weather clear',
                'gamerule dodaylightcycle false', 'gamerule doweathercycle false')})
                Game.SetTipMessage('调试工具： 已切换测试环境')
            elif key=='51':# 数字3
                comp = clientApi.GetEngineCompFactory().CreatePlayerView(clientApi.GetLevelId())
                profile = not comp.GetUIProfile()
                comp.SetUIProfile(profile)
                Game.SetTipMessage('调试工具： 已设置为'+('Pocket'if profile else'经典')+'UI')
    def Update(self):
        self._srv.update()

    def Destroy(self):
        self._srv.stop()