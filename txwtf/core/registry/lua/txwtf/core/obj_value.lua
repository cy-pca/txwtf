function txwtf.core.obj_get(obj_id)
   -- returns the value of the object referenced by the key list
   
   local obj_data = txwtf.core.getobj(obj_id, 1)
   if obj_data == nil then
      return nil
   end

   local obj = txwtf.core.zip(obj_data[1], obj_data[2])
   local value = nil
   if txwtf.core.has_key(obj, "value") then
      value = obj.value
   end

   if value == txwtf.NIL then
      value = nil
   end
   
   return value
end

function txwtf.core.obj_value(key_list)
   -- returns the value of the object referenced by the key list

   local obj_id = txwtf.core.obj_id(key_list)
   if obj_id == nil then
      return nil
   end

   return txwtf.core.obj_get(obj_id)
end
