function txwtf.core.set_all_values(collapsed_dict_list, mod_time, expire, root_id)
   -- set values using txwtf.core.obj_set for each value in the
   -- collapsed dict
   local len = txwtf.core.tablelength(collapsed_dict_list)
   local idx = 1
   while idx <= len do
      local num_args = collapsed_dict_list[idx]
      local key_list = {}
      for i=1,num_args-1 do
	 table.insert(key_list, collapsed_dict_list[idx+i])
      end
      local value = collapsed_dict_list[idx+num_args]
      txwtf.core.obj_set(key_list, value, mod_time, expire, root_id)
      idx = idx + num_args + 1
   end
   return true
end
