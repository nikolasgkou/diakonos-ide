package org.diakonos.supervisor

import com.intellij.openapi.components.PersistentStateComponent
import com.intellij.openapi.components.Service
import com.intellij.openapi.components.State
import com.intellij.openapi.components.Storage
import com.intellij.openapi.components.StoragePathMacros

@Service(Service.Level.PROJECT)
@State(name = "DiakonosSessionCard", storages = [Storage(StoragePathMacros.PRODUCT_WORKSPACE_FILE)])
class SessionCard : PersistentStateComponent<SessionCard.Data> {
  class Data {
    var name: String = ""
    var goal: String = ""
    var completion: String = ""
  }
  private var data = Data()
  override fun getState(): Data = data
  override fun loadState(state: Data) { data = state }
}
