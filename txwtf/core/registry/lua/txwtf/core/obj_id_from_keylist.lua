function txwtf.core.obj_id_from_keylist(key_list, mod_time)
   -- given a key_list, returns a unique id
   -- TODO: use a serial number
   local id = txwtf.root_id
   local sep = ":"
   local len = txwtf.core.tablelength(key_list)
   for i=1,len do
      id = id..sep..key_list[i]
   end
   return id.."@"..mod_time
end
